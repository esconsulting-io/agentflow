"""Short-TTL cache for the per-agent guardrail rows behind an execution plan.

``resolve_guardrail_execution_plan`` runs on every user turn and again on
every delegated sub-agent dispatch (``tool_executor`` does not forward the
parent's plan), so a fan-out turn pays N+1 ``list_active_agent_guardrails``
queries. Those rows include the tenant enablement gate and change when an admin edits
an assignment or tenant enablement, which is
orders of magnitude rarer than a turn.

What is cached, and what deliberately is not
--------------------------------------------

Only the raw agent instance rows with their tenant enablement are cached. The finished
``GuardrailExecutionPlan`` is NOT, because it is a function of two inputs
this key cannot express:

- ``runtime_resource_decisions(get_auth_principal())`` — a per-principal
  signed scope overlay that can drop a non-mandatory guardrail. Two users in
  the same tenant hitting the same agent are entitled to different plans, so
  caching the plan under ``(tenant, agent_id)`` would let one principal's
  scope decide another's enforcement. That is an authorization leak, not a
  staleness bug.
- ``is_first_message`` — a per-turn filter. Keeping it outside the cache
  lets one entry serve both the first turn and every later one.

Both filters, and the full ``_runtime_from_row`` validation, therefore still
run on every call. Re-running them is pure Python over a handful of rows and
is negligible next to the query being removed.

Aliasing
--------

Cached rows are handed out by reference, not copied. The only field that leaves
this module in a mutable shape is the jsonb ``config`` dict, and the single
consumer of it — ``_runtime_from_row`` — parks a ``MappingProxyType`` view of
it on ``GuardrailRuntime.config`` before any evaluator sees it. That view costs
one object per row instead of a deep copy per read, and a consumer that tries
to write raises ``TypeError`` at the offending line rather than silently
aliasing one tenant's config into every later caller's plan. Every caller of
``validate_guardrail_config`` was checked: all of them read.

Coherency
---------

Entries are keyed by ``(tenant, agent_id)``. ``agents.id`` is a
``varchar(255)`` that can hold slug-shaped ids, and one process serves many
tenants from many engines, so the tenant half is load-bearing rather than
decorative. When no tenant is in context the read runs uncached: there is no
key that would be safe to share.

Invalidation is tenant-wide and fires from every writer of
``agent_guardrails`` (see ``_AgentCatalogMixin``). Tenant-wide rather than
per-agent for the reason ``framework/artifacts/catalog.py`` gives: a writer
that knows only the tenant can never pick the wrong agent to clear. The TTL
is the backstop for staleness invalidation cannot reach — a write committed
on another replica, a migration, or the bootstrap catalog sweep — and it
bounds that window at ``_CACHE_TTL_SECONDS``.
"""

from __future__ import annotations

from typing import Any

from framework.utils.local_ttl_cache import MISSING, TtlLruCache

# The budget-cap cache in ``framework/services/tenant_config_service.py``
# established 60s as the accepted staleness window for an admin-edited
# setting read on a per-call hot path. Guardrail assignments change far less
# often than a tenant cap, and every in-process writer busts the entry, so
# the same window applies with room to spare.
_CACHE_TTL_SECONDS = 60.0

# Tenant count is bounded; agent count is not. Cap the map so a tenant with
# thousands of agents cannot grow it without limit, evicting least-recently
# used first.
_MAX_ENTRIES = 2048

_cache: TtlLruCache[tuple[str, str], list[dict[str, Any]]] = TtlLruCache(
    max_entries=_MAX_ENTRIES,
    ttl_seconds=_CACHE_TTL_SECONDS,
)


def current_guardrail_cache_tenant() -> str | None:
    """Tenant half of the cache key, or ``None`` when the cache must be bypassed.

    Imported lazily: ``framework.database.connection`` imports the PostgreSQL
    layer, which imports ``_AgentCatalogMixin``, which imports this module —
    a module-level import here would close that cycle.
    """
    from framework.database.connection import get_current_tenant

    return get_current_tenant()


async def list_active_agent_guardrails_cached(db: Any, agent_id: str) -> list[dict[str, Any]]:
    """Active ``agent_guardrails`` rows for ``agent_id``, cached per tenant.

    Rows are shared, not copied — see the module docstring. Treat the returned
    list and everything reachable from it as read-only.
    """
    tenant = current_guardrail_cache_tenant()
    if not tenant:
        return await db.list_active_agent_guardrails(agent_id)

    key = (tenant, agent_id)
    # An agent with no guardrails caches as an empty list, which is a real
    # answer rather than a miss — hence the ``MISSING`` sentinel test rather
    # than a truthiness one.
    cached = _cache.get(key)
    if cached is not MISSING:
        return cached

    fetched = await db.list_active_agent_guardrails(agent_id)
    _cache.set(key, fetched)
    return fetched


def invalidate_agent_guardrail_cache(tenant: str) -> None:
    """Drop every cached entry for ``tenant``.

    Called once the ``agent_guardrails`` write that motivated it has committed,
    so the next turn reads the new assignment instead of waiting out the TTL.
    The tenant is required rather than defaulted to the ambient ContextVar:
    every writer defers this call to an ``after_commit`` event that runs on the
    sync greenlet, where that ContextVar is not guaranteed to still hold the
    tenant whose rows were written.
    """
    if not tenant:
        raise ValueError("tenant must be a non-empty string")
    _cache.delete_where(lambda key: key[0] == tenant)


def clear_agent_guardrail_cache() -> None:
    """Drop every entry for every tenant. Test hook and shutdown helper."""
    _cache.clear()


__all__ = [
    "clear_agent_guardrail_cache",
    "current_guardrail_cache_tenant",
    "invalidate_agent_guardrail_cache",
    "list_active_agent_guardrails_cached",
]

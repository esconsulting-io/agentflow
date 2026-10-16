"""Memoize raw guardrail assignments within one request, never across turns.

Every request root resets the shared tool-context cache. A new message therefore
reads committed assignments on any worker, while repeated delegated calls can
reuse rows. Principal scopes, cadence, and row validation still run per resolve.
"""

from __future__ import annotations

from typing import Any

from framework.context.tool_context import current_request_cache, ensure_request_cache

_REQUEST_CACHE_KEY = "guardrail_assignments"


def current_guardrail_cache_tenant() -> str | None:
    # The PostgreSQL catalog imports this module during connection startup.
    from framework.database.connection import get_current_tenant

    return get_current_tenant()


async def list_active_agent_guardrails_cached(db: Any, agent_id: str) -> list[dict[str, Any]]:
    tenant = current_guardrail_cache_tenant()
    if not tenant:
        return await db.list_active_agent_guardrails(agent_id)

    rows_by_agent = ensure_request_cache().setdefault(_REQUEST_CACHE_KEY, {})
    key = (tenant, agent_id)
    if key not in rows_by_agent:
        rows_by_agent[key] = await db.list_active_agent_guardrails(agent_id)
    return rows_by_agent[key]


def invalidate_agent_guardrail_cache(tenant: str) -> None:
    """After a commit, also refresh any later resolves in the writing request."""
    if not tenant:
        raise ValueError("tenant must be a non-empty string")
    cache = current_request_cache.get()
    if cache is not None:
        rows_by_agent = cache.get(_REQUEST_CACHE_KEY, {})
        for key in list(rows_by_agent):
            if key[0] == tenant:
                del rows_by_agent[key]


def clear_agent_guardrail_cache() -> None:
    cache = current_request_cache.get()
    if cache is not None:
        cache.pop(_REQUEST_CACHE_KEY, None)

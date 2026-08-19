"""Background refresh worker for active per-user MCP tool projections."""

from __future__ import annotations

from typing import Any
import uuid

from config.settings import (
    MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE,
    MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY,
    MCP_TOOL_PROJECTION_TTL_SECONDS,
)
from framework.database.connection import set_current_tenant
from framework.mcp.projection_refresh import refresh_projection_candidates
from framework.mcp.service import McpService
from framework.utils.redis_pool import get_shared_redis, redis_key_segment

# A full default page can require multiple bounded provider round trips per
# concurrency wave. Keep the lease beyond that expected worst case; expiry is
# only the crash backstop because successful workers release it immediately.
_POLL_LEASE_SECONDS = 15 * 60


async def _release_poll_lease(redis: Any, key: str, owner: str) -> None:
    try:
        await redis.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end",
            1,
            key,
            owner,
        )
    except Exception:  # noqa: BLE001 - expiry remains the cleanup backstop
        return


async def poll_tenant(
    tenant: str,
    *,
    stale_after_seconds: int = MCP_TOOL_PROJECTION_TTL_SECONDS,
    batch_size: int = MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE,
    concurrency: int = MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY,
) -> int:
    """Refresh one bounded batch for a tenant and return the success count."""
    set_current_tenant(tenant)
    redis: Any | None = None
    lease_key = f"agentflow:mcp:projection-refresh:{redis_key_segment(tenant)}"
    lease_owner = uuid.uuid4().hex
    lease_acquired = False
    try:
        redis = await get_shared_redis()
        lease_acquired = redis is None
        if redis is not None:
            try:
                lease_acquired = bool(await redis.set(lease_key, lease_owner, ex=_POLL_LEASE_SECONDS, nx=True))
            except Exception:  # noqa: BLE001 - do not let every replica stampede providers
                return 0
        if not lease_acquired:
            return 0
        candidates = await McpService.list_oauth_projection_refresh_candidates(
            stale_after_seconds=stale_after_seconds,
            limit=batch_size,
        )
        return await refresh_projection_candidates(
            credentials=candidates,
            tenant_id=tenant,
            concurrency=concurrency,
            reason="background_worker",
        )
    finally:
        if redis is not None and lease_acquired:
            await _release_poll_lease(redis, lease_key, lease_owner)
        set_current_tenant(None)


__all__ = ["poll_tenant"]

"""Background refresh worker for active per-user MCP tool projections.

``app.lifespan._run_mcp_projection_refresh_worker`` calls ``poll_tenant`` once per initialised tenant per interval.
A per-tenant Redis lease lets one replica refresh a tenant at a time, so replicas do not stampede providers. When
Redis is not configured (a single-process deployment) the poll runs without a lease; when Redis is configured but
the lease cannot be taken, the poll is skipped and the next interval retries.
"""

from __future__ import annotations

from typing import Any
import uuid

from config.settings import (
    MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE,
    MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY,
    MCP_TOOL_PROJECTION_TTL_SECONDS,
)
from framework.database.connection import tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.mcp.projection_refresh import refresh_projection_candidates
from framework.mcp.service import McpService
from framework.utils.redis_pool import get_shared_redis, redis_key_segment

logger = get_logger()

# A full default page can require multiple bounded provider round trips per
# concurrency wave. Keep the lease beyond that expected worst case; expiry is
# only the crash backstop because successful workers release it immediately.
_POLL_LEASE_SECONDS = 15 * 60
_RELEASE_OWNED_LEASE_SCRIPT = (
    "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) else return 0 end"
)


async def poll_tenant(
    tenant: str,
    *,
    stale_after_seconds: int = MCP_TOOL_PROJECTION_TTL_SECONDS,
    batch_size: int = MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE,
    concurrency: int = MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY,
) -> int:
    """Refresh one bounded batch for a tenant and return the success count."""
    lease_key = f"agentflow:mcp:projection-refresh:{redis_key_segment(tenant)}"
    lease_owner = uuid.uuid4().hex
    async with tenant_context(tenant):
        redis: Any | None = await get_shared_redis()
        if redis is not None:
            try:
                lease_acquired = bool(await redis.set(lease_key, lease_owner, ex=_POLL_LEASE_SECONDS, nx=True))
            except Exception:  # noqa: BLE001 - without the lease every replica would stampede providers.
                logger.warning(
                    "MCP projection refresh skipped: Redis lease unavailable",
                    event="mcp.projection_refresh.lease_unavailable",
                    data={"tenant": tenant},
                    exc_info=True,
                )
                return 0
            if not lease_acquired:
                return 0
        try:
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
            if redis is not None:
                try:
                    await redis.eval(_RELEASE_OWNED_LEASE_SCRIPT, 1, lease_key, lease_owner)
                except Exception:  # noqa: BLE001 - lease expiry remains the cleanup backstop.
                    logger.warning(
                        "MCP projection refresh lease release failed; it expires on its own",
                        event="mcp.projection_refresh.lease_release_failed",
                        data={"tenant": tenant},
                        exc_info=True,
                    )


__all__ = ["poll_tenant"]

"""Background refresh worker for active per-user MCP tool projections.

``app.lifespan._run_mcp_projection_refresh_worker`` calls ``poll_tenant`` once per initialised tenant per interval.
A per-tenant Redis lease lets one replica refresh a tenant at a time, so replicas do not stampede providers. When
Redis is not configured (a single-process deployment) the poll runs without a lease; when Redis is configured but
the lease cannot be taken, the poll is skipped and the next interval retries.
"""

from __future__ import annotations

import asyncio
from typing import Any
import uuid

from agentflow_core.agent_catalog.shared_registry import get_agent_registry
from agentflow_core.config.settings import (
    MCP_TOOL_PROJECTION_REFRESH_BATCH_SIZE,
    MCP_TOOL_PROJECTION_REFRESH_CONCURRENCY,
    MCP_TOOL_PROJECTION_TTL_SECONDS,
)
from agentflow_core.database.connection import tenant_context
from agentflow_core.integrations.mcp_projection_refresh import refresh_projection_candidates
from agentflow_core.mcp.credentials import headers_for_credential
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import McpServerRecord
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.redis_pool import get_shared_redis, redis_key_segment
from agentflow_core.utils.redis_scripts import get_redis_script

logger = get_logger()

# Provider work must stop before the crash-backstop lease expires, even for unusually large configured pages.
_POLL_LEASE_SECONDS = 15 * 60
_POLL_WORK_SECONDS = _POLL_LEASE_SECONDS - 60
_LEASE_RELEASE_SECONDS = 10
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
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    lease_key = f"agentflow:mcp:projection-refresh:{redis_key_segment(tenant)}"
    lease_owner = uuid.uuid4().hex
    async with tenant_context(tenant):
        redis: Any | None = await get_shared_redis()
        work_deadline = asyncio.get_running_loop().time() + _POLL_WORK_SECONDS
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
        refreshed = 0
        try:
            async with asyncio.timeout_at(work_deadline):
                candidates = await McpService.list_oauth_projection_refresh_candidates(
                    stale_after_seconds=stale_after_seconds,
                    limit=batch_size,
                )
                refreshed = await refresh_projection_candidates(
                    credentials=candidates,
                    tenant_id=tenant,
                    concurrency=concurrency,
                    reason="background_worker",
                )
                servers = await McpService.list_notified_servers(limit=batch_size)
                credentials = await McpService.list_tenant_runtime_credentials(
                    server.id for server in servers if server.auth_type == "static_headers"
                )
                semaphore = asyncio.Semaphore(concurrency)

                async def refresh_catalog(server: McpServerRecord) -> None:
                    nonlocal refreshed
                    async with semaphore:
                        try:
                            headers: dict[str, str] = {}
                            if server.auth_type == "static_headers":
                                credential = credentials.get(server.id)
                                if credential is None:
                                    raise ValueError("MCP tenant credential is missing")
                                headers = headers_for_credential(
                                    credential,
                                    credential_scope="tenant",
                                    supports_async=False,
                                    tenant_id=tenant,
                                    tenant_context_header=server.tenant_context_header,
                                )
                            elif server.tenant_context_header:
                                headers[server.tenant_context_header] = tenant
                            discovery = await McpService.discover_url(server.endpoint_url, headers=headers)
                            await McpService.update_server_catalog(
                                server.id, discovery=discovery, expected_server=server
                            )
                            tool_registry.invalidate_tenant_state()
                            await get_agent_registry().invalidate_cache()
                            refreshed += 1
                        except Exception as exc:  # noqa: BLE001 - retain notification for the next leased poll
                            logger.warning(
                                "MCP notified catalog refresh failed",
                                event="mcp.catalog.refresh_failed",
                                data={"server_id": server.id, "error": redact_text(str(exc))},
                                exc_info=True,
                            )

                async with asyncio.TaskGroup() as tasks:
                    for server in servers:
                        tasks.create_task(refresh_catalog(server))
        except TimeoutError:
            logger.warning(
                "MCP refresh poll reached its lease-safe deadline; pending work will retry",
                event="mcp.projection_refresh.poll_timeout",
                data={"tenant": tenant},
            )
        finally:
            if redis is not None:
                try:
                    async with asyncio.timeout(_LEASE_RELEASE_SECONDS):
                        await get_redis_script(redis, _RELEASE_OWNED_LEASE_SCRIPT)(keys=[lease_key], args=[lease_owner])
                except Exception:  # noqa: BLE001 - lease expiry remains the cleanup backstop.
                    logger.warning(
                        "MCP projection refresh lease release failed; it expires on its own",
                        event="mcp.projection_refresh.lease_release_failed",
                        data={"tenant": tenant},
                        exc_info=True,
                    )
        return refreshed


__all__ = ["poll_tenant"]

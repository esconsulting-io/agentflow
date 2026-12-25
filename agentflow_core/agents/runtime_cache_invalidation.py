"""Invalidate the affected runtime caches after a committed catalog mutation."""

from collections.abc import Callable
from typing import Protocol

from agentflow_core.database.connection import get_current_tenant
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import invalidate_tenant_prompt_block_cache
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.registry import GlobalToolRegistry

logger = get_logger()


class _AgentCache(Protocol):
    async def invalidate_cache(self, agent_id: str | None, /) -> None: ...


async def invalidate_runtime_caches_after_commit(
    *agent_ids: str,
    tools: bool,
    operation: str,
    tool_state: GlobalToolRegistry,
    registry_factory: Callable[[], _AgentCache],
) -> None:
    """Best-effort cache invalidation after an irreversible database commit."""
    unique_agent_ids = list(dict.fromkeys(agent_ids))

    def warn(action: str, cache: str, exc: Exception, agent_id: str | None = None, *, exc_info: bool = False) -> None:
        data = {"operation": operation, "agent_ids": unique_agent_ids, "cache": cache}
        if agent_id is not None:
            data["agent_id"] = agent_id
        logger.warning(
            f"Failed to {action} after committed {operation}: {redact_text(str(exc))}",
            event="agent.cache_invalidation_failed",
            data=data,
            exc_info=(type(exc), exc, exc.__traceback__) if exc_info else None,
        )

    tenant_id = get_current_tenant()
    if tenant_id is not None:
        try:
            # Complete the existing broadcast before the next worker reads the
            # independently cached resource disclosures.
            invalidation = invalidate_tenant_prompt_block_cache(tenant_id)
            if invalidation is not None:
                await invalidation
        except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
            warn("invalidate prompt blocks", "prompt_blocks", exc, exc_info=True)

    if tools:
        try:
            tool_state.invalidate_tenant_state()
        except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
            warn("invalidate tenant tool state", "tools", exc, exc_info=True)

    try:
        registry = registry_factory()
    except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
        warn("acquire agent registry", "agent_registry", exc, exc_info=True)
        return

    cache_ids: tuple[str | None, ...] = tuple(unique_agent_ids) or (None,)
    for agent_id in cache_ids:
        try:
            await registry.invalidate_cache(agent_id)
        except Exception as exc:  # noqa: BLE001 - the database mutation is already committed.
            warn("invalidate agent cache", "agent", exc, agent_id, exc_info=True)

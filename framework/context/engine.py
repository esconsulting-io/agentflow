"""
Context Engine — @context_block decorator and registry.

Mirrors the @tool pattern: decorated async functions are auto-discovered at
startup and registered with the global context block registry. Each block
declares which agent(s) it belongs to via the ``agent`` parameter.

At request time, ``build_blocks`` runs builders in parallel and returns a
``dict[str, str]`` of name -> rendered content, ready for injection into
runtime_prompt_blocks.

Results are cached per-user with a TTL so repeated requests (including the
pre-warm call when the user opens the chat page) avoid redundant GraphQL
round-trips. The caller (PromptMixin) also keeps a per-execution snapshot
so sub-agents build their own blocks independently.

Usage:
    from framework.context.engine import context_block

    @context_block(agent="MainAgent", name="crm_context")
    async def build_crm_context_block() -> str:
        ...
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

BlockBuilder = Callable[[], Coroutine[Any, Any, str | None]]

# User-scoped TTL cache for built context blocks.
# Key: "{user_id}:{agent_name}", Value: (blocks_dict, timestamp).
_context_cache: dict[str, tuple[dict[str, str], float]] = {}
_CONTEXT_CACHE_TTL_SEC = 300  # 5 minutes
_CONTEXT_CACHE_MAX_SIZE = 200


def _evict_expired_context() -> None:
    now = time.time()
    expired = [k for k, (_, ts) in _context_cache.items() if now - ts > _CONTEXT_CACHE_TTL_SEC]
    for k in expired:
        _context_cache.pop(k, None)


def _maybe_evict_lru_context() -> None:
    if len(_context_cache) > _CONTEXT_CACHE_MAX_SIZE:
        sorted_items = sorted(_context_cache.items(), key=lambda x: x[1][1])
        to_remove = max(1, len(sorted_items) // 5)
        for k, _ in sorted_items[:to_remove]:
            _context_cache.pop(k, None)


def invalidate_user_context_cache() -> None:
    """Remove all cache entries for the current user/tenant."""
    from framework.context.tool_context import get_tenant_id, get_user_id

    user_id = get_user_id()
    if not user_id:
        return
    tenant_id = get_tenant_id() or "_"
    prefix = f"{tenant_id}:{user_id}:"
    stale = [k for k in _context_cache if k.startswith(prefix)]
    for k in stale:
        _context_cache.pop(k, None)


def _get_cache_key(agent_name: str) -> str | None:
    from framework.context.tool_context import get_tenant_id, get_user_id

    user_id = get_user_id()
    if not user_id:
        return None
    tenant_id = get_tenant_id() or "_"
    return f"{tenant_id}:{user_id}:{agent_name}"


@dataclass(slots=True)
class ContextBlockRegistration:
    name: str
    builder: BlockBuilder
    agents: list[str]


class ContextBlockRegistry:
    """Global registry for context blocks, populated by @context_block decorators."""

    def __init__(self) -> None:
        self._blocks: dict[str, ContextBlockRegistration] = {}

    def register(self, registration: ContextBlockRegistration) -> None:
        if registration.name in self._blocks:
            logger.debug("Replacing context block '%s'", registration.name)
        self._blocks[registration.name] = registration
        logger.debug(
            "Registered context block '%s' for agents: %s",
            registration.name,
            registration.agents or "all",
        )

    def get_blocks_for_agent(self, agent_name: str) -> list[ContextBlockRegistration]:
        return [reg for reg in self._blocks.values() if not reg.agents or agent_name in reg.agents]

    def get_all_blocks(self) -> list[ContextBlockRegistration]:
        return list(self._blocks.values())

    async def build_blocks(
        self,
        agent_name: str,
        *,
        names: list[str] | None = None,
    ) -> dict[str, str]:
        """Build context blocks for an agent, running builders in parallel.

        Checks the user-scoped TTL cache first. On miss, builds all blocks
        and stores the result.

        Args:
            agent_name: Active agent name (filters blocks by agent assignment).
            names: If provided, only build blocks with these names.

        Returns:
            dict mapping block name to rendered content string.
        """
        # Cache lookup (only for full builds, not filtered by names).
        cache_key = _get_cache_key(agent_name) if not names else None
        if cache_key:
            cached = _context_cache.get(cache_key)
            if cached is not None:
                blocks, cached_at = cached
                age_sec = time.time() - cached_at
                if age_sec < _CONTEXT_CACHE_TTL_SEC:
                    logger.debug(
                        "build_blocks(%s): cache HIT (age=%.0fs)",
                        agent_name,
                        age_sec,
                    )
                    return dict(blocks)

        wall_start = time.perf_counter()

        candidates = self.get_blocks_for_agent(agent_name)
        if names:
            name_set = set(names)
            candidates = [c for c in candidates if c.name in name_set]

        if not candidates:
            return {}

        built = await asyncio.gather(
            *(self._run_builder_timed(reg) for reg in candidates),
            return_exceptions=True,
        )

        results: dict[str, str] = {}
        had_builder_failure = False
        block_timings: list[str] = []
        for reg, result in zip(candidates, built, strict=True):
            if isinstance(result, Exception):
                had_builder_failure = True
                logger.warning("Context block '%s' failed: %s", reg.name, result)
                continue
            content, elapsed_ms = result
            block_timings.append(f"{reg.name}={elapsed_ms:.0f}ms")
            if isinstance(content, str) and content.strip():
                results[reg.name] = content.strip()

        wall_ms = (time.perf_counter() - wall_start) * 1000
        logger.debug(
            "build_blocks(%s): %.0fms wall [%s]",
            agent_name,
            wall_ms,
            ", ".join(block_timings),
        )

        if cache_key and not had_builder_failure:
            _evict_expired_context()
            _maybe_evict_lru_context()
            _context_cache[cache_key] = (dict(results), time.time())

        return results

    @staticmethod
    async def _run_builder_timed(reg: ContextBlockRegistration) -> tuple[str | None, float]:
        start = time.perf_counter()
        content = await reg.builder()
        elapsed_ms = (time.perf_counter() - start) * 1000
        return content, elapsed_ms


global_context_registry = ContextBlockRegistry()


def context_block(
    agent: str | list[str],
    name: str,
) -> Callable[[BlockBuilder], BlockBuilder]:
    """Decorator to register an async function as a context block.

    Mirrors ``@tool(agent=..., name=...)`` — the decorated function is
    auto-registered with the global context block registry at import time.

    Args:
        agent: Agent name(s) this block is assigned to.
        name: Unique block name (used as key in runtime_prompt_blocks).
    """
    if isinstance(agent, str):
        agents = [agent.strip()] if agent.strip() else []
    elif isinstance(agent, list):
        agents = [a.strip() for a in agent if isinstance(a, str) and a.strip()]
    else:
        raise TypeError(f"agent must be str | list[str], got {type(agent)}")

    def decorator(fn: BlockBuilder) -> BlockBuilder:
        registration = ContextBlockRegistration(
            name=name,
            builder=fn,
            agents=agents,
        )
        global_context_registry.register(registration)
        return fn

    return decorator

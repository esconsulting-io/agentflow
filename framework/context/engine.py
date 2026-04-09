# pyright: reportGeneralTypeIssues=false
"""
Context Engine — @context_block decorator and registry.

Mirrors the @tool pattern: decorated async functions are auto-discovered at
startup and registered with the global context block registry. Each block
declares which agent(s) it belongs to via the ``agent`` parameter.

At request time, ``build_blocks`` runs builders in parallel and returns a
``dict[str, str]`` of name -> rendered content, ready for injection into
runtime_prompt_blocks.

Each block is cached independently with its own TTL so that stable data
(e.g. CRM profile, field mappings) survives across many requests while
volatile data (e.g. task counts) refreshes on a shorter cycle.

Usage:
    from framework.context.engine import context_block

    @context_block(agent="MainAgent", name="crm_context", ttl=1800)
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


@dataclass(slots=True)
class ContextBlockRegistration:
    name: str
    builder: BlockBuilder
    agents: list[str]
    ttl: int | None = None  # Per-block TTL in seconds; None = use default


class ContextBlockRegistry:
    """Global registry for context blocks, populated by @context_block decorators.

    Owns the per-block TTL cache so that cache lifecycle is tied to the
    registry instance rather than to module-level state.
    """

    DEFAULT_TTL_SEC = 300  # 5 minutes
    MAX_TTL_SEC = 3600  # ceiling for eviction sweep
    MAX_CACHE_SIZE = 1200  # ~200 users × 6 blocks

    def __init__(self) -> None:
        self._blocks: dict[str, ContextBlockRegistration] = {}
        # Per-block TTL cache.
        # Key: "{tenant}:{user}:{agent}:{block_name}", Value: (content, write_time, access_time).
        self._cache: dict[str, tuple[str, float, float]] = {}

    # -- Registration ---------------------------------------------------------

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

    # -- Cache management -----------------------------------------------------

    def invalidate_user_cache(self) -> None:
        """Remove all cache entries for the current user/tenant."""
        from framework.context.tool_context import get_tenant_id, get_user_id

        user_id = get_user_id()
        if not user_id:
            return
        tenant_id = get_tenant_id() or "_"
        prefix = f"{tenant_id}:{user_id}:"
        stale = [k for k in self._cache if k.startswith(prefix)]
        for k in stale:
            self._cache.pop(k, None)

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [k for k, (_, write_ts, _access_ts) in self._cache.items() if now - write_ts > self.MAX_TTL_SEC]
        for k in expired:
            self._cache.pop(k, None)

    def _evict_if_oversized(self) -> None:
        if len(self._cache) > self.MAX_CACHE_SIZE:
            sorted_items = sorted(self._cache.items(), key=lambda x: x[1][2])
            to_remove = max(1, len(sorted_items) // 5)
            for k, _ in sorted_items[:to_remove]:
                self._cache.pop(k, None)

    @staticmethod
    def _cache_key(agent_name: str, block_name: str) -> str | None:
        from framework.context.tool_context import get_tenant_id, get_user_id

        user_id = get_user_id()
        if not user_id:
            return None
        tenant_id = get_tenant_id() or "_"
        return f"{tenant_id}:{user_id}:{agent_name}:{block_name}"

    # -- Block building -------------------------------------------------------

    async def build_blocks(
        self,
        agent_name: str,
        *,
        names: list[str] | None = None,
    ) -> dict[str, str]:
        """Build context blocks for an agent, running builders in parallel.

        Each block is cached independently with its own TTL. Only expired
        blocks are rebuilt on a given call.

        Args:
            agent_name: Active agent name (filters blocks by agent assignment).
            names: If provided, only build blocks with these names.

        Returns:
            dict mapping block name to rendered content string.
        """
        candidates = self.get_blocks_for_agent(agent_name)
        if names:
            name_set = set(names)
            candidates = [c for c in candidates if c.name in name_set]

        if not candidates:
            return {}

        # Check per-block cache and partition into hits vs misses.
        results: dict[str, str] = {}
        to_build: list[ContextBlockRegistration] = []
        now = time.time()
        cache_hit_names: list[str] = []

        for reg in candidates:
            cache_key = self._cache_key(agent_name, reg.name)
            if cache_key:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    content, write_ts, _access_ts = cached
                    block_ttl = reg.ttl if reg.ttl is not None else self.DEFAULT_TTL_SEC
                    if now - write_ts < block_ttl:
                        self._cache[cache_key] = (content, write_ts, now)
                        if content:
                            results[reg.name] = content
                        cache_hit_names.append(reg.name)
                        continue
            to_build.append(reg)

        if not to_build:
            logger.debug(
                "build_blocks(%s): full cache HIT [%s]",
                agent_name,
                ", ".join(cache_hit_names),
            )
            return results

        # Rebuild only the expired/missing blocks in parallel.
        wall_start = time.perf_counter()

        built = await asyncio.gather(
            *(self._run_builder_timed(reg) for reg in to_build),
            return_exceptions=True,
        )

        block_timings: list[str] = []
        for reg, result in zip(to_build, built, strict=True):
            if isinstance(result, Exception):
                logger.warning("Context block '%s' failed: %s", reg.name, result)
                continue
            content, elapsed_ms = result
            block_timings.append(f"{reg.name}={elapsed_ms:.0f}ms")
            cache_key = self._cache_key(agent_name, reg.name)
            if isinstance(content, str) and content.strip():
                stripped = content.strip()
                results[reg.name] = stripped
                if cache_key:
                    write_now = time.time()
                    self._cache[cache_key] = (stripped, write_now, write_now)
            elif cache_key:
                write_now = time.time()
                self._cache[cache_key] = ("", write_now, write_now)

        self._evict_expired()
        self._evict_if_oversized()

        wall_ms = (time.perf_counter() - wall_start) * 1000
        logger.debug(
            "build_blocks(%s): %.0fms wall, %d cached / %d built [%s]",
            agent_name,
            wall_ms,
            len(cache_hit_names),
            len(to_build),
            ", ".join(block_timings),
        )

        return results

    @staticmethod
    async def _run_builder_timed(reg: ContextBlockRegistration) -> tuple[str | None, float]:
        start = time.perf_counter()
        content = await reg.builder()
        elapsed_ms = (time.perf_counter() - start) * 1000
        return content, elapsed_ms


global_context_registry = ContextBlockRegistry()


def invalidate_user_context_cache() -> None:
    """Module-level convenience — delegates to the global registry."""
    global_context_registry.invalidate_user_cache()


def context_block(
    agent: str | list[str],
    name: str,
    ttl: int | None = None,
) -> Callable[[BlockBuilder], BlockBuilder]:
    """Decorator to register an async function as a context block.

    Mirrors ``@tool(agent=..., name=...)`` — the decorated function is
    auto-registered with the global context block registry at import time.

    Args:
        agent: Agent name(s) this block is assigned to.
        name: Unique block name (used as key in runtime_prompt_blocks).
        ttl: Cache TTL in seconds. None uses the registry default (5 min).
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
            ttl=ttl,
        )
        global_context_registry.register(registration)
        return fn

    return decorator

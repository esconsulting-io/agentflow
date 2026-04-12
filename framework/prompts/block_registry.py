"""Unified prompt block registry and @prompt_block decorator.

All prompt blocks — static strings, sync renderers, and async builders —
are registered here. This is the single source of truth for block metadata.

Block types:
  - Static:    content stored directly, no builder needed (e.g. role, communication)
  - Sync:      sync_renderer called at prompt-build time (e.g. datetime, custom)
  - Async:     async builder called at request time with TTL caching (e.g. crm_context, knowledge_bases)

Configurable blocks (configurable=True) are shown in the prompt configuration
UI and can be enabled/disabled per agent per user. Runtime blocks (configurable=False)
are injected automatically based on context.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any, Literal

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

Tier = Literal["agent", "session", "turn"]
BlockBuilder = Callable[..., Coroutine[Any, Any, str | None]]
SyncRenderer = Callable[..., str]


@dataclass(slots=True)
class PromptBlockRegistration:
    name: str
    description: str = ""
    tier: Tier = "session"
    agents: list[str] = field(default_factory=list)
    content: str | None = None
    builder: BlockBuilder | None = None
    sync_renderer: SyncRenderer | None = None
    needs_agent_name: bool = False
    ttl: int | None = None
    category: str = "context"
    configurable: bool = False


class PromptBlockRegistry:
    """Global registry for all prompt blocks."""

    DEFAULT_TTL_SEC = 300
    MAX_TTL_SEC = 3600
    MAX_CACHE_SIZE = 1200

    def __init__(self) -> None:
        self._blocks: dict[str, PromptBlockRegistration] = {}
        self._cache: dict[str, tuple[str, float, float]] = {}

    def register(self, registration: PromptBlockRegistration) -> None:
        if registration.name in self._blocks:
            logger.debug("Replacing prompt block '%s'", registration.name)
        self._blocks[registration.name] = registration

    def register_static_block(
        self,
        name: str,
        content: str,
        *,
        description: str = "",
        category: str = "core",
        agents: list[str] | None = None,
    ) -> None:
        self.register(
            PromptBlockRegistration(
                name=name,
                description=description,
                tier="agent",
                agents=agents or [],
                content=content,
                category=category,
                configurable=True,
            )
        )

    def register_sync_block(
        self,
        name: str,
        renderer: SyncRenderer,
        *,
        description: str = "",
        needs_agent_name: bool = False,
        category: str = "context",
        agents: list[str] | None = None,
        configurable: bool = True,
    ) -> None:
        """Register a synchronous dynamic block (e.g. datetime, custom context)."""
        self.register(
            PromptBlockRegistration(
                name=name,
                description=description,
                tier="agent",
                agents=agents or [],
                sync_renderer=renderer,
                needs_agent_name=needs_agent_name,
                category=category,
                configurable=configurable,
            )
        )

    def get_blocks_for_agent(
        self,
        agent_name: str,
        *,
        tier: Tier | None = None,
    ) -> list[PromptBlockRegistration]:
        results = []
        for reg in self._blocks.values():
            if reg.agents and agent_name not in reg.agents:
                continue
            if tier is not None and reg.tier != tier:
                continue
            results.append(reg)
        return results

    def get_block(self, name: str) -> PromptBlockRegistration | None:
        return self._blocks.get(name)

    def get_all_blocks(self) -> list[PromptBlockRegistration]:
        return list(self._blocks.values())

    def get_configurable_blocks(self) -> list[PromptBlockRegistration]:
        """Get blocks shown in the prompt configuration UI."""
        return [reg for reg in self._blocks.values() if reg.configurable]

    def render_block_sync(self, name: str, context: dict[str, Any] | None = None) -> str:
        """Render a block synchronously. Works for static and sync_renderer blocks.

        For static blocks, returns content directly.
        For sync_renderer blocks, calls the renderer with context.
        For async-only or missing blocks, returns empty string.

        All sync renderers must accept an optional context dict parameter.
        """
        reg = self._blocks.get(name)
        if reg is None:
            if name.startswith("artifact_"):
                from framework.artifacts.artifact import ARTIFACTS

                spec = ARTIFACTS.get(name.removeprefix("artifact_"))
                if spec:
                    return spec.prompt or spec.default_prompt
            return ""

        if reg.content is not None and reg.sync_renderer is None:
            return reg.content

        if reg.sync_renderer is not None:
            try:
                return reg.sync_renderer(context or {}) or ""
            except (ValueError, TypeError, RuntimeError) as e:
                logger.warning("Failed to render sync block '%s': %s", name, e)
                return ""

        return ""

    def get_block_category(self, name: str) -> str:
        """Get the category for a block."""
        reg = self._blocks.get(name)
        if reg is not None:
            return reg.category
        # Artifact blocks default to capabilities
        if name.startswith("artifact_"):
            return "capabilities"
        return "capabilities"

    def invalidate_user_cache(self) -> None:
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
        expired = [k for k, (_, write_ts, _) in self._cache.items() if now - write_ts > self.MAX_TTL_SEC]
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

    async def build_blocks(
        self,
        agent_name: str,
        *,
        tier: Tier | None = None,
        names: list[str] | None = None,
    ) -> dict[str, str]:
        """Build async prompt blocks for an agent, running builders in parallel.

        Static and sync_renderer blocks return content directly.
        Async blocks are cached with per-block TTL.
        """
        candidates = self.get_blocks_for_agent(agent_name, tier=tier)
        if names:
            name_set = set(names)
            candidates = [c for c in candidates if c.name in name_set]

        if not candidates:
            return {}

        results: dict[str, str] = {}
        to_build: list[PromptBlockRegistration] = []
        now = time.time()

        for reg in candidates:
            if reg.content is not None and reg.builder is None:
                results[reg.name] = reg.content
                continue

            if reg.builder is None:
                continue

            cache_key = self._cache_key(agent_name, reg.name)
            if cache_key:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    content, write_ts, _ = cached
                    block_ttl = reg.ttl if reg.ttl is not None else self.DEFAULT_TTL_SEC
                    if now - write_ts < block_ttl:
                        self._cache[cache_key] = (content, write_ts, now)
                        if content:
                            results[reg.name] = content
                        continue
            to_build.append(reg)

        if not to_build:
            return results

        built = await asyncio.gather(
            *(self._run_builder_timed(reg, agent_name) for reg in to_build),
            return_exceptions=True,
        )

        for reg, result in zip(to_build, built, strict=True):
            if isinstance(result, BaseException):
                logger.warning("Prompt block '%s' failed: %s", reg.name, result)
                continue
            content, _ = result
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
        return results

    @staticmethod
    async def _run_builder_timed(
        reg: PromptBlockRegistration,
        agent_name: str,
    ) -> tuple[str | None, float]:
        assert reg.builder is not None
        start = time.perf_counter()
        if reg.needs_agent_name:
            content = await reg.builder(agent_name)
        else:
            content = await reg.builder()
        elapsed_ms = (time.perf_counter() - start) * 1000
        return content, elapsed_ms


global_prompt_block_registry = PromptBlockRegistry()


def invalidate_user_prompt_block_cache() -> None:
    global_prompt_block_registry.invalidate_user_cache()


def static_block(
    name: str,
    content: str,
    *,
    category: str = "core",
    description: str = "",
) -> str:
    """Register a static prompt block and return the content string.

    Self-registering: importing the module triggers registration.
    The returned string is the same content passed in, so block
    constants remain importable.

    Usage::

        from framework.prompts.block_registry import static_block

        ERROR_HANDLING = static_block(
            "error_handling",
            \"\"\"When a tool call fails, recover intelligently...\"\"\",
            category="capabilities",
            description="Recovery strategies for tool failures and error types",
        )

    This replaces the old 3-file pattern (define string, register in
    blocks/__init__.py, add to agent_blocks.py) with a 2-file pattern
    (define + register here, add to agent_blocks.py).
    """
    global_prompt_block_registry.register_static_block(
        name,
        content,
        category=category,
        description=description,
    )
    return content


def prompt_block(
    name: str,
    *,
    agent: str | list[str] = "",
    tier: Tier = "session",
    ttl: int | None = None,
    category: str = "context",
    needs_agent_name: bool = False,
) -> Callable[[BlockBuilder], BlockBuilder]:
    """Decorator to register an async function as a prompt block.

    Usage:
        @prompt_block(name="crm_context", agent=["MainAgent", "RecordsAgent"], tier="session", ttl=1800)
        async def build_crm_context() -> str:
            ...
    """
    if isinstance(agent, str):
        agents = [agent.strip()] if agent.strip() else []
    elif isinstance(agent, list):
        agents = [a.strip() for a in agent if isinstance(a, str) and a.strip()]
    else:
        raise TypeError(f"agent must be str | list[str], got {type(agent)}")

    def decorator(fn: BlockBuilder) -> BlockBuilder:
        registration = PromptBlockRegistration(
            name=name,
            tier=tier,
            agents=agents,
            builder=fn,
            needs_agent_name=needs_agent_name,
            ttl=ttl,
            category=category,
        )
        global_prompt_block_registry.register(registration)
        return fn

    return decorator

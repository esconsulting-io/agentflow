"""Unified prompt block registry and @prompt_block decorator.

All prompt blocks — static strings and async builders — are registered
here. This is the single source of truth for block metadata.

Block types:
  - Static:    content stored directly, no builder needed (e.g. role, communication)
  - Async:     async builder called at request time with TTL caching (e.g. crm_context, knowledge_bases)

Configurable blocks (configurable=True) are shown in the prompt configuration
UI and can be enabled/disabled per agent per user. Runtime blocks (configurable=False)
are injected automatically based on context.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
import inspect
import time
from typing import Any, Literal, get_args

from framework.logging.enhanced_logger import get_logger

logger = get_logger()

Tier = Literal["agent", "session"]
Category = Literal["core", "capabilities", "context"]
BlockBuilder = Callable[..., Coroutine[Any, Any, str | None]]
ScopeKeyGetter = Callable[[], str]

_VALID_CATEGORIES: frozenset[str] = frozenset(get_args(Category))


@dataclass(slots=True)
class PromptBlockRegistration:
    name: str
    description: str = ""
    tier: Tier = "session"
    agents: list[str] = field(default_factory=list)
    content: str | None = None
    builder: BlockBuilder | None = None
    ttl: int | None = None
    category: Category = "context"
    configurable: bool = False
    order: int | None = None
    no_cache: bool = False
    """When True, ``build_blocks`` skips the per-block TTL cache for both reads
    and writes. Prefer ``scope_key`` over ``no_cache`` for blocks whose content
    depends on stable per-request scope — the scope hash becomes part of the
    cache key so the block caches correctly across calls that share the same
    scope."""
    scope_key: ScopeKeyGetter | None = None
    """Optional callable returning a short string summarizing the per-call
    scope that affects this block's rendered output (e.g. a hash of the
    allowed-KB-ids contextvar). When set, its value is appended to the cache
    key so blocks that vary with request-scoped allowlists can still be cached
    without returning stale content for a differently-scoped call.
    Mutually exclusive with ``no_cache=True`` — if both are set, ``no_cache``
    wins."""

    def __post_init__(self) -> None:
        if self.category not in _VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category {self.category!r} for block {self.name!r}. "
                f"Expected one of: {sorted(_VALID_CATEGORIES)}"
            )


class PromptBlockRegistry:
    """Global registry for all prompt blocks.

    The block cache is **process-local**: it lives in ``self._cache`` as an
    in-memory dict. This means warmth from ``POST /agent/context/warm`` only
    benefits subsequent requests that land on the **same worker** — under a
    round-robin load balancer, the first chat request on a different worker
    pays the cold-build cost even if warm_context already ran elsewhere.

    The trade-off is deliberate: backing this with Redis would cross-pollinate
    tenants' contextvar state (scope allowlists, agent_id bindings) and
    require structural changes to the builder contract. For deployments that
    need cross-worker warmth, enable session affinity on the load balancer
    (e.g. ALB ``stickiness.enabled=true`` with the ``lb_cookie`` strategy).
    """

    DEFAULT_TTL_SEC = 300
    MAX_TTL_SEC = 3600
    MAX_CACHE_SIZE = 1200

    def __init__(self) -> None:
        self._blocks: dict[str, PromptBlockRegistration] = {}
        self._cache: dict[str, tuple[str, float, float]] = {}

    def _register(self, registration: PromptBlockRegistration) -> None:
        existing = self._blocks.get(registration.name)
        if existing is not None and existing != registration:
            logger.warning(
                "Replacing prompt block '%s' — second registration takes over. "
                "Common cause: two folders (framework + customer) with the same name.",
                registration.name,
            )
        self._blocks[registration.name] = registration

    def _register_static_block(
        self,
        name: str,
        content: str,
        *,
        description: str = "",
        category: Category = "core",
        agents: list[str] | None = None,
        order: int | None = None,
    ) -> None:
        self._register(
            PromptBlockRegistration(
                name=name,
                description=description,
                tier="agent",
                agents=agents or [],
                content=content,
                category=category,
                configurable=True,
                order=order,
            )
        )

    def list(
        self,
        agent_name: str | None = None,
        *,
        tier: Tier | None = None,
        renderable_only: bool = False,
    ) -> list[PromptBlockRegistration]:
        """Return blocks targeting ``agent_name``, optionally filtered by tier.

        A block targets an agent when its ``agents`` list is empty (global) or
        contains the requested name. When ``agent_name`` is ``None``, agent
        filtering is skipped entirely — every block is returned (subject to
        the other filters).

        If ``renderable_only`` is set, blocks with no ``content`` and no
        ``builder`` are excluded — after the sync-renderer retirement there
        should be no such blocks, but the flag is kept for defence-in-depth
        against partially-registered entries.
        """
        results = []
        for reg in self._blocks.values():
            if agent_name is not None and reg.agents and agent_name not in reg.agents:
                continue
            if tier is not None and reg.tier != tier:
                continue
            if renderable_only and reg.content is None and reg.builder is None:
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

    def render_block_sync(self, name: str) -> str:
        """Return a registered block's static content, or ``""``.

        Async-builder blocks (@prompt_block) cannot be rendered through this
        synchronous path — they're built via ``build_blocks`` in the
        per-request gather. This method exists so ``PromptBuilder.build``
        (which runs during sync prompt assembly) can safely ask for any
        block's content and get the empty-string fallback for async blocks
        instead of erroring.
        """
        reg = self._blocks.get(name)
        if reg is None or reg.content is None:
            return ""
        return reg.content

    def get_block_category(self, name: str) -> str:
        """Get the category for a block, or ``"capabilities"`` if unknown."""
        reg = self._blocks.get(name)
        return reg.category if reg is not None else "capabilities"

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

    def invalidate_tenant_cache(self, tenant_id: str) -> None:
        """Evict every cached block for ``tenant_id`` across all users.

        Use after catalog mutations (skill / artifact-type / KB assignments)
        that change what every tenant user sees — per-user invalidation would
        only help the admin who made the change and leave everyone else with
        stale ``<available_*>`` blocks until their per-entry TTL expires.

        ``tenant_id`` is required explicitly: the CRUD endpoints that need
        this don't set the ``tool_context.current_tenant_id`` contextvar
        (that's only populated on the chat / tool-execution path), so
        reading it from context would silently miss every cached entry.
        """
        prefix = f"{tenant_id}:"
        stale = [k for k in self._cache if k.startswith(prefix)]
        for k in stale:
            self._cache.pop(k, None)

    def _evict_expired(self) -> None:
        now = time.monotonic()
        expired = [k for k, (_, write_ts, _) in self._cache.items() if now - write_ts > self.MAX_TTL_SEC]
        for k in expired:
            self._cache.pop(k, None)

    def _evict_if_oversized(self) -> None:
        """Evict oldest entries when the cache exceeds ``MAX_CACHE_SIZE``.

        Per-tenant fair share: sort within each tenant by last-access, then
        evict the oldest entries only from tenants that exceed their fair
        share (``MAX_CACHE_SIZE // num_tenants``). A noisy tenant cannot push
        another tenant's hot entries out — each tenant's working set is
        isolated from every other tenant's churn.
        """
        if len(self._cache) <= self.MAX_CACHE_SIZE:
            return

        by_tenant: dict[str, list[tuple[str, tuple[str, float, float]]]] = {}
        for key, value in self._cache.items():
            tenant_id = key.split(":", 1)[0]
            by_tenant.setdefault(tenant_id, []).append((key, value))

        # Floor of 1 keeps the degenerate case (num_tenants >= MAX_CACHE_SIZE)
        # from collapsing fair_share to 0 and wiping the cache entirely. Every
        # tenant retains at least one entry even under pathological scale.
        fair_share = max(1, self.MAX_CACHE_SIZE // max(1, len(by_tenant)))
        for entries in by_tenant.values():
            if len(entries) <= fair_share:
                continue
            entries.sort(key=lambda item: item[1][2])
            excess = len(entries) - fair_share
            for key, _ in entries[:excess]:
                self._cache.pop(key, None)

        # Fair-share can leave the cache above MAX_CACHE_SIZE when tenants
        # outnumber the cap (each already at their floor of 1). We can't
        # continue to keep everyone, so fall back to global LRU for the
        # overflow — least-bad option given we're structurally unable to
        # honour both "fair share" and "bounded memory" in that regime.
        if len(self._cache) > self.MAX_CACHE_SIZE:
            overflow = len(self._cache) - self.MAX_CACHE_SIZE
            by_age = sorted(self._cache.items(), key=lambda item: item[1][2])
            for key, _ in by_age[:overflow]:
                self._cache.pop(key, None)

    @staticmethod
    def _cache_key(reg: PromptBlockRegistration, agent_name: str) -> str | None:
        from framework.context.tool_context import get_tenant_id, get_user_id

        user_id = get_user_id()
        if not user_id:
            return None
        tenant_id = get_tenant_id() or "_"
        base = f"{tenant_id}:{user_id}:{agent_name}:{reg.name}"
        if reg.scope_key is None:
            return base
        try:
            extra = reg.scope_key()
        except Exception as e:  # noqa: BLE001 — scope_key must not break cache reads
            logger.warning(f"Prompt block '{reg.name}' scope_key raised {e!r}; treating as no-cache for this call")
            return None
        if not extra:
            return base
        return f"{base}:{extra}"

    @staticmethod
    def _emit_cache_metric(event: str, block_name: str) -> None:
        """Emit a hit/miss metric for the per-block cache.

        ``event`` is one of ``"hit"`` / ``"miss"`` / ``"skip_no_cache"`` /
        ``"skip_no_user"``. Routes through the shared ``safe_increment``
        helper so a telemetry outage never breaks prompt rendering.
        """
        from framework.observability.metrics import safe_increment

        safe_increment(
            "prompt_block_cache",
            tags=[f"event:{event}", f"block:{block_name}"],
        )

    async def build_blocks(
        self,
        agent_name: str,
        *,
        tier: Tier | None = None,
        names: list[str] | None = None,
    ) -> dict[str, str]:
        """Build async prompt blocks for an agent, running builders in parallel.

        Static blocks return content directly. Async blocks are cached with
        per-block TTL.
        """
        candidates = self.list(agent_name, tier=tier)
        if names:
            name_set = set(names)
            candidates = [c for c in candidates if c.name in name_set]

        if not candidates:
            return {}

        results: dict[str, str] = {}
        to_build: list[PromptBlockRegistration] = []
        now = time.monotonic()

        for reg in candidates:
            if reg.content is not None and reg.builder is None:
                results[reg.name] = reg.content
                continue

            if reg.builder is None:
                continue

            if reg.no_cache:
                self._emit_cache_metric("skip_no_cache", reg.name)
                to_build.append(reg)
                continue

            cache_key = self._cache_key(reg, agent_name)
            if cache_key:
                cached = self._cache.get(cache_key)
                if cached is not None:
                    content, write_ts, _ = cached
                    block_ttl = reg.ttl if reg.ttl is not None else self.DEFAULT_TTL_SEC
                    if now - write_ts < block_ttl:
                        self._cache[cache_key] = (content, write_ts, now)
                        self._emit_cache_metric("hit", reg.name)
                        if content:
                            results[reg.name] = content
                        continue
                self._emit_cache_metric("miss", reg.name)
            else:
                self._emit_cache_metric("skip_no_user", reg.name)
            to_build.append(reg)

        if not to_build:
            return results

        built = await asyncio.gather(
            *(self._run_builder_timed(reg, agent_name) for reg in to_build),
            return_exceptions=True,
        )

        for reg, result in zip(to_build, built, strict=True):
            if isinstance(result, BaseException):
                logger.warning(f"Prompt block '{reg.name}' failed: {result}")
                continue
            content, _ = result
            if reg.no_cache:
                if isinstance(content, str) and content.strip():
                    results[reg.name] = content.strip()
                continue
            cache_key = self._cache_key(reg, agent_name)
            if isinstance(content, str) and content.strip():
                stripped = content.strip()
                results[reg.name] = stripped
                if cache_key:
                    write_now = time.monotonic()
                    self._cache[cache_key] = (stripped, write_now, write_now)
            elif cache_key:
                write_now = time.monotonic()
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
        if _builder_takes_agent_name(reg.builder):
            content = await reg.builder(agent_name)
        else:
            content = await reg.builder()
        elapsed_ms = (time.perf_counter() - start) * 1000
        return content, elapsed_ms


prompt_block_registry = PromptBlockRegistry()


def _builder_takes_agent_name(fn: Callable[..., Any]) -> bool:
    """True if fn's signature has an ``agent_name`` parameter.

    Used instead of an explicit ``needs_agent_name`` flag — the signature
    already tells us whether the builder wants the current agent name.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    return "agent_name" in sig.parameters


def invalidate_user_prompt_block_cache() -> None:
    prompt_block_registry.invalidate_user_cache()


def invalidate_tenant_prompt_block_cache(tenant_id: str) -> None:
    """Evict every cached prompt block for ``tenant_id`` across all users.

    Use after catalog mutations (skill / artifact-type / KB assignments).
    See ``PromptBlockRegistry.invalidate_tenant_cache`` for rationale on why
    ``tenant_id`` is required (vs. reading from a contextvar).
    """
    prompt_block_registry.invalidate_tenant_cache(tenant_id)


def static_block(
    name: str,
    content: str,
    *,
    agent: str | list[str] | None = None,
    category: Category = "core",
    order: int | None = None,
    description: str = "",
) -> str:
    """Register a static prompt block and return the content string.

    Self-registering: importing the module triggers registration.
    The returned string is the same content passed in, so block
    constants remain importable (``SOUL = static_block(...)``).

    Usage::

        from framework.prompts.block_registry import static_block

        ERROR_HANDLING = static_block(
            "error_handling",
            \"\"\"When a tool call fails, recover intelligently...\"\"\",
            agent=["MainAgent"],
            category="capabilities",
            order=85,
        )
    """
    agents = _normalize_agents(agent)
    prompt_block_registry._register_static_block(
        name,
        content,
        agents=agents,
        category=category,
        order=order,
        description=description,
    )
    return content


def prompt_block(
    name: str | None = None,
    *,
    agent: str | list[str] | None = None,
    tier: Tier = "session",
    ttl: int | None = None,
    category: Category = "context",
    order: int | None = None,
    no_cache: bool = False,
    scope_key: ScopeKeyGetter | None = None,
    configurable: bool = False,
) -> Callable[[BlockBuilder], BlockBuilder]:
    """Decorator to register an async function as a prompt block.

    Name resolution, in order of preference:
      1. Explicit ``name=`` kwarg.
      2. The enclosing folder name when called from a PROMPT.py file during
         filesystem discovery (set by ``framework.prompts.discovery``).
      3. The decorated function's own name, as a last-resort fallback.

    If the decorated function has an ``agent_name`` parameter, the current
    agent's name is passed at build time (detected via ``inspect.signature``).

    ``no_cache=True`` skips the per-block TTL cache so per-call request state
    (e.g. scope contextvars) is always reflected in the rendered output.

    ``configurable=True`` surfaces the block in the prompt configuration UI
    so admins can toggle it per-agent.

    Usage::

        # In a PROMPT.py file — name inferred from the folder:
        @prompt_block(agent=["MainAgent", "RecordsAgent"], ttl=1800)
        async def render() -> str:
            ...

        # Standalone (not discovered from a folder) — explicit name:
        @prompt_block(name="crm_context", agent=[...], ttl=1800)
        async def build_crm_context() -> str:
            ...
    """
    agents = _normalize_agents(agent)

    def decorator(fn: BlockBuilder) -> BlockBuilder:
        resolved = name or _folder_name_from_discovery() or fn.__name__
        registration = PromptBlockRegistration(
            name=resolved,
            tier=tier,
            agents=agents,
            builder=fn,
            ttl=ttl,
            category=category,
            order=order,
            no_cache=no_cache,
            scope_key=scope_key,
            configurable=configurable,
        )
        prompt_block_registry._register(registration)
        return fn

    return decorator


def _folder_name_from_discovery() -> str | None:
    """Local import to avoid the ``prompts.discovery → prompts.block_registry`` cycle at import time."""
    try:
        from framework.prompts.discovery import current_discovery_folder_name
    except ImportError:
        return None
    return current_discovery_folder_name()


def normalize_agents(agent: str | list[str] | None) -> list[str]:
    """Normalize ``agent=`` / ``agents:`` input to a clean list of names.

    Accepts ``None``, an empty string, a single agent name, or a list of
    names. Whitespace is stripped; empty strings are dropped; duplicates
    are deduplicated (first occurrence wins). Anything else raises
    ``TypeError``.

    Single normalization used by ``@prompt_block``, ``@artifact``,
    ``static_block``, ``@tool``, and YAML-frontmatter discovery. Keeping one
    function prevents subtle divergence in what each kind of registration
    accepts.
    """
    if agent is None or agent == "":
        return []
    if isinstance(agent, str):
        name = agent.strip()
        return [name] if name else []
    if isinstance(agent, list):
        return list(dict.fromkeys(a.strip() for a in agent if isinstance(a, str) and a.strip()))
    raise TypeError(f"agent must be str | list[str] | None, got {type(agent).__name__}")


# Backwards-compat alias — internal callers previously used the private name.
_normalize_agents = normalize_agents

"""Unified prompt block registry and @prompt_block decorator.

All prompt blocks — static strings and async builders — are registered
here. This is the single source of truth for block metadata.

Block types:
  - Static:    content stored directly, no builder needed (e.g. role, communication)
  - Dynamic:   async builder called at request time with TTL caching (e.g. company_context, available_skills)

Configurable blocks (configurable=True) are shown in the prompt configuration
UI and can be enabled/disabled per agent per user. Runtime blocks (configurable=False)
are injected automatically based on context.

Empty-state convention:
  Dynamic builders may signal "skip this block for the current request" by
  raising :class:`PromptBlockEmpty`. The block is omitted from the rendered
  prompt and (for cacheable blocks) an empty entry is written to the cache so
  the next request returns the same result without re-running the builder.
  Builders may also return an empty string for the same effect; raising the
  exception is preferred because it makes the intent explicit.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Mapping
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field, fields, replace
import inspect
import re
import time
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast, get_args

from framework.content_sources import ContentSource
from framework.context.tool_context import (
    get_agent_id,
    get_conversation_metadata,
    get_personalization,
    get_tenant_id,
    get_tools,
    get_user_id,
)
from framework.database.connection import resolved_tenant_name
from framework.database.proposed_assignments import proposed_setup_sha256
from framework.evals.context import active_prompt_eval_environment, evaluation_prompt_active
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_histogram, safe_increment
from framework.prompts.agent_targets import (
    prompt_block_targets_runtime_agent,
    validate_prompt_block_agents,
    validate_prompt_block_roles,
)
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.metadata_overrides import (
    prompt_block_available,
    prompt_block_order,
    prompt_block_registrations_with_overrides,
    prompt_block_ttl,
)
from framework.security.redaction import exception_log_data
from framework.utils import redis_pool
from framework.utils.async_tasks import bounded_gather, fire_and_forget
from framework.utils.prompt_read_budget import prompt_database_reads
from framework.utils.validation import is_unpadded_str, validate_unique_string_list

if TYPE_CHECKING:
    from framework.database.base import PromptBlockDefinition

logger = get_logger()

BlockValueT = TypeVar("BlockValueT")

Category = Literal["core", "capabilities", "context"]
PromptMessage = Literal["system", "user"]
PromptBlockType = Literal["static", "dynamic"]
PromptMode = Literal["cached", "real_time"]
PromptScope = Literal["conversation", "turn"]
PromptBlockCacheScope = Literal["user", "tenant"]
PromptBlockAgentCacheScope = Literal["agent", "shared"]
BlockBuilder = Callable[..., Coroutine[Any, Any, str | None]]
ScopeKeyGetter = Callable[[], str]

_VALID_CATEGORIES: frozenset[str] = frozenset(get_args(Category))
_VALID_MESSAGES: frozenset[str] = frozenset(get_args(PromptMessage))
_VALID_MODES: frozenset[str] = frozenset(get_args(PromptMode))
_VALID_SCOPES: frozenset[str] = frozenset(get_args(PromptScope))
_VALID_CACHE_SCOPES: frozenset[str] = frozenset(get_args(PromptBlockCacheScope))
_VALID_AGENT_CACHE_SCOPES: frozenset[str] = frozenset(get_args(PromptBlockAgentCacheScope))
_PROMPT_BLOCK_TAG_RE = re.compile(r"^[a-z_][a-z0-9_]*$")
_CONTEXT_SURFACE_PROMPT_BLOCK_NAMES = frozenset({"request_context", "system_reminders", "system_events"})
_DEFAULT_TTL_SEC = 300
_MAX_TTL_SEC = 3600
_MAX_PROMPT_BLOCK_BODY_CHARS = 200_000
_DISTRIBUTED_INVALIDATION_TTL_SEC = _MAX_TTL_SEC * 2
_DISTRIBUTED_TENANT_INVALIDATION_PREFIX = "agentflow:prompt_block_cache:tenant:"
_DISTRIBUTED_USER_INVALIDATION_PREFIX = "agentflow:prompt_block_cache:user:"
_DISTRIBUTED_BLOCK_INVALIDATION_PREFIX = "agentflow:prompt_block_cache:block:"
_DISTRIBUTED_GLOBAL_BLOCK_INVALIDATION_PREFIX = "agentflow:prompt_block_cache:block_global:"
PROMPT_BLOCK_BUILDER_TIMEOUT_SECONDS = 2.0
# Budget for building one request's prompt blocks: the chat preparation budget, and the whole-build deadline for a
# conversation scope's first, stored system prompt.
CONTEXT_BLOCKS_TIMEOUT_SECONDS = 8.0
_current_prompt_block_name: ContextVar[str | None] = ContextVar(
    "current_prompt_block_name",
    default=None,
)


@dataclass(frozen=True, slots=True)
class PromptContext:
    """Runtime context passed to dynamic prompt block builders that accept ``ctx``."""

    agent_name: str
    tenant_id: str | None = None
    user_id: str | None = None
    agent_id: str | None = None
    personalization: dict[str, Any] | None = None
    available_tool_names: frozenset[str] | None = None
    user_timezone: str | None = None

    @classmethod
    def current(cls, *, agent_name: str, user_timezone: str | None = None) -> PromptContext:

        return cls(
            agent_name=agent_name,
            tenant_id=get_tenant_id(),
            user_id=get_user_id(),
            agent_id=get_agent_id(),
            user_timezone=user_timezone,
            personalization=get_personalization(),
            available_tool_names=get_tools(),
        )


def default_prompt_block_message(scope: PromptScope) -> PromptMessage:
    """Return the default message placement for a validated prompt-block scope."""
    return "user" if scope == "turn" else "system"


def default_prompt_block_mode(scope: PromptScope) -> PromptMode:
    """Return the default freshness mode for a validated prompt-block scope."""
    return "real_time" if scope == "turn" else "cached"


def validate_prompt_mode(value: str | None, *, default: PromptMode) -> PromptMode:
    """Validate prompt block mode values."""
    if value is None:
        return default
    if value not in _VALID_MODES:
        raise PromptBlockContractError(f"Invalid prompt block mode {value!r}. Expected one of: {sorted(_VALID_MODES)}")
    return cast(PromptMode, value)


def validate_prompt_block_placement(
    *,
    scope: Any,
    message: Any,
    block_name: str | None = None,
) -> None:
    """Reject prompt-block placement metadata that has no stable routing semantics."""
    target = f" for block {block_name!r}" if block_name else ""
    if scope not in _VALID_SCOPES:
        raise PromptBlockContractError(
            f"Invalid prompt block scope {scope!r}{target}. Expected one of: {sorted(_VALID_SCOPES)}"
        )
    if message not in _VALID_MESSAGES:
        raise PromptBlockContractError(
            f"Invalid prompt block message {message!r}{target}. Expected one of: {sorted(_VALID_MESSAGES)}"
        )
    if scope == "turn" and message == "system":
        raise PromptBlockContractError("prompt block message must be 'user' when scope is 'turn'" + target)


@dataclass(frozen=True, slots=True)
class PromptBlockPlacement:
    """Resolved prompt block placement metadata."""

    message: PromptMessage
    mode: PromptMode
    scope: PromptScope


def resolve_prompt_block_placement(
    *,
    block_name: str | None = None,
    updates: Mapping[str, Any] | None = None,
    default_message: str | None = None,
    default_mode: str | None = None,
    default_scope: str | None = None,
) -> PromptBlockPlacement:
    """Resolve prompt-block placement fields from defaults plus explicit updates."""
    if updates is None:
        values: Mapping[str, Any] = {}
    elif isinstance(updates, Mapping):
        values = updates
    else:
        raise PromptBlockContractError("prompt block placement updates must be an object")

    raw_scope = values.get("scope", default_scope or "conversation")
    if "message" in values:
        raw_message = values["message"]
    elif "scope" in values or default_message is None:
        raw_message = default_prompt_block_message(raw_scope)
    else:
        raw_message = default_message
    validate_prompt_block_placement(scope=raw_scope, message=raw_message, block_name=block_name)
    scope = cast(PromptScope, raw_scope)
    message = cast(PromptMessage, raw_message)
    target = f" for block {block_name!r}" if block_name else ""

    if "mode" in values:
        raw_mode = values["mode"]
        if raw_mode is None:
            raise PromptBlockContractError(f"Invalid prompt block mode None{target}")
    elif "scope" in values or default_mode is None:
        raw_mode = default_prompt_block_mode(scope)
    else:
        raw_mode = default_mode
    mode = validate_prompt_mode(cast(str | None, raw_mode), default=default_prompt_block_mode(scope))

    return PromptBlockPlacement(message=message, mode=mode, scope=scope)


def validate_prompt_block_name(name: str) -> str:
    """Validate a prompt block name: an XML-tag-compatible slug that is not a reserved context surface."""
    if not isinstance(name, str):
        raise PromptBlockContractError("prompt block name must be a string")
    if not name:
        raise PromptBlockContractError("prompt block name cannot be empty")
    if name != name.strip():
        raise PromptBlockContractError("prompt block name cannot contain leading or trailing whitespace")
    if name in _CONTEXT_SURFACE_PROMPT_BLOCK_NAMES:
        raise PromptBlockContractError(f"Prompt block name {name!r} is reserved for a context surface envelope")
    if not _PROMPT_BLOCK_TAG_RE.fullmatch(name):
        raise PromptBlockContractError(
            f"Invalid prompt block name {name!r}. Names must be XML-tag-compatible "
            "lowercase letters, digits, and underscores, and may not start with a digit."
        )
    return name


def validate_prompt_tags(tags: Any) -> list[str]:
    """Validate exact public prompt block tag lists."""
    if tags is None:
        return []
    return validate_unique_string_list(
        tags, list_label="prompt block tags", item_label="prompt block tag", error=PromptBlockContractError
    )


def prompt_block_is_wrapped(name: str, body: str) -> bool:
    stripped = body.strip()
    open_tag = f"<{name}>"
    close_tag = f"</{name}>"
    return stripped.startswith(open_tag) and stripped.endswith(close_tag)


def wrap_prompt_block(name: str, body: str | None) -> str:
    """Validate, trim, and wrap prompt block body text with ``<name>`` tags.

    Asymmetric strip: leading newlines are removed but leading spaces/tabs are
    preserved so callers can emit intentionally-indented bodies (e.g.
    ``"  outstanding: 7"``) and have the indentation survive wrapping. All
    trailing whitespace (spaces, tabs, newlines) is cleaned so non-pipeline
    builders that emit stray trailing whitespace do not leak it into output.
    """
    tag = validate_prompt_block_name(name)
    if body is None:
        return ""
    text = body.lstrip("\r\n").rstrip()
    if not text.strip():
        return ""
    if len(text) > _MAX_PROMPT_BLOCK_BODY_CHARS:
        raise ValueError(
            f"Prompt block {tag!r} body exceeds {_MAX_PROMPT_BLOCK_BODY_CHARS} characters ({len(text)} provided)"
        )
    if prompt_block_is_wrapped(tag, text):
        return text.strip()
    return f"<{tag}>\n{text}\n</{tag}>"


def prompt_block_is_preloadable(
    reg: PromptBlockRegistration,
    metadata_override: PromptBlockDefinition | None = None,
) -> bool:
    """Return True when a dynamic block is safe to precompute before a turn.

    Preloadable blocks are stable conversation context whose output can be reused
    from the per-block cache. Turn-scoped, real-time, static, disabled, and
    explicitly no-cache blocks should not run during page-load warmup.
    """
    if reg.builder is None or reg.no_cache or not prompt_block_available(metadata_override):
        return False

    placement = registration_placement(reg, metadata_override)

    return placement.scope == "conversation" and placement.mode == "cached"


def registration_placement(
    reg: PromptBlockRegistration,
    override: PromptBlockDefinition | None,
) -> PromptBlockPlacement:
    """Return a registered block's placement: an applicable DB row's placement replaces the registration's."""
    if override is None:
        assert reg.message is not None and reg.mode is not None and reg.scope is not None
        return PromptBlockPlacement(message=reg.message, mode=reg.mode, scope=reg.scope)
    return PromptBlockPlacement(
        message=override.message,
        mode=override.mode,
        scope=override.scope,
    )


@contextlib.contextmanager
def prompt_block_name_context(name: str):
    """Bind the current prompt block name for the duration of a call.

    Used by discovery (folder name) and by the registry's builder runner to
    keep the active block name available while rendering.
    """
    token = _current_prompt_block_name.set(validate_prompt_block_name(name))
    try:
        yield
    finally:
        _current_prompt_block_name.reset(token)


class SkipPromptBlockCache(BaseException):
    """Control-flow signal: render this body but do NOT cache it.

    Inherits from :class:`BaseException` so well-meaning ``except Exception:``
    clauses in block builders cannot accidentally swallow the signal. Mirrors
    Python's own control-flow exceptions (:class:`KeyboardInterrupt`,
    :class:`SystemExit`, :class:`GeneratorExit`, :class:`StopIteration`).

    Builders should raise this only for narrow, recognized transient states
    where rendering can degrade gracefully but writing that degraded result
    to the TTL cache would make future healthy requests stale.
    """

    def __init__(self, content: str | None = None, *, reason: str | None = None) -> None:
        super().__init__(reason or "prompt block result should not be cached")
        self.content = content
        self.reason = reason


class PromptBlockEmpty(BaseException):
    """Control-flow signal: omit this block from the rendered prompt.

    Inherits from :class:`BaseException` so block builders that wrap their
    work in ``except Exception:`` cannot accidentally swallow the signal.

    For cacheable blocks, an empty entry is still written to the per-block
    cache so subsequent requests short-circuit without re-running the builder.
    """


@dataclass(slots=True)
class PromptBlockRegistration:
    name: str
    _content_source: ContentSource | None = field(default=None, init=False, repr=False, compare=False)
    description: str = ""
    agents: list[str] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)
    content: str | None = None
    builder: BlockBuilder | None = None
    builder_argument: Literal["context", "agent_name", "none"] = field(init=False, repr=False, default="none")
    ttl: int | None = None
    category: Category = "context"
    configurable: bool = False
    order: int | None = None
    message: PromptMessage | None = None
    mode: PromptMode | None = None
    scope: PromptScope | None = None
    tags: list[str] = field(default_factory=list)
    default_enabled: bool = True
    """When False, the block is excluded from every default composition
    (``get_agent_blocks`` and ``default_prompt_block_ids``) while remaining
    registered, catalog-visible, and explicitly enableable through a prompt
    config that lists it."""
    direct_only: bool = False
    """When True, the block renders only at DIRECT invocation position (a
    promoted sub-agent-as-root still counts as DIRECT); the runtime suppresses
    it at DELEGATED position. The gate keys on invocation position, never on
    class kind."""
    snapshot: Literal["conversation_start"] | None = None

    supports_evaluation: bool = False
    """Opt dynamic builders into isolated evaluation prompts. They must not read
    human-specific or live business context. Evaluations exclude other builders
    before cache lookup, including metadata body overrides and warmups."""
    no_cache: bool = False
    """When True, ``build_blocks`` skips the per-block TTL cache for both reads
    and writes. Prefer ``scope_key`` over ``no_cache`` for blocks whose content
    depends on stable per-request scope — the scope hash becomes part of the
    cache key so the block caches correctly across calls that share the same
    scope. Cannot be combined with ``scope_key`` (registration raises)."""
    scope_key: ScopeKeyGetter | None = None
    """Optional callable returning a short string summarizing the per-call
    scope that affects this block's rendered output (e.g. a hash of the
    allowed-KB-ids contextvar). When set, its value is appended to the cache
    key so blocks that vary with request-scoped allowlists can still be cached
    without returning stale content for a differently-scoped call. Cannot be
    combined with ``no_cache=True`` (registration raises)."""
    cache_scope: PromptBlockCacheScope = "user"
    agent_cache_scope: PromptBlockAgentCacheScope = "agent"
    """Whether this block's cache entry is agent-specific.

    Use ``"shared"`` only for builders whose output is independent of the
    requesting agent. Blocks that bind ``agent_id`` or include agent-scoped
    memory/catalogs must keep the default ``"agent"`` scope.
    """

    async def render(self, agent_name: str, user_timezone: str | None) -> str | None:
        """Invoke the registered dynamic builder for this agent on initial and frozen turns."""
        if self.builder is None:
            raise PromptBlockContractError(f"Static prompt block {self.name!r} has no dynamic builder")
        if self.builder_argument == "context":
            return await self.builder(PromptContext.current(agent_name=agent_name, user_timezone=user_timezone))
        if self.builder_argument == "agent_name":
            return await self.builder(agent_name)
        return await self.builder()

    @property
    def snapshot_metadata_key(self) -> str | None:
        return f"llm_prompt_snapshot_{self.name}" if self.snapshot == "conversation_start" else None

    def __post_init__(self) -> None:
        if self.builder is not None:
            signature = inspect.signature(self.builder)
            argument_names = signature.parameters.keys() & {"ctx", "context", "agent_name"}
            try:
                if argument_names:
                    bound = signature.bind(object())
                    if bound.arguments.keys() != argument_names:
                        raise TypeError("ambiguous or misplaced prompt builder argument")
                    self.builder_argument = "agent_name" if "agent_name" in argument_names else "context"
                else:
                    signature.bind()
            except TypeError as exc:
                raise PromptBlockContractError(
                    f"Invalid builder signature for prompt block {self.name!r}: {signature}"
                ) from exc
        if type(self.supports_evaluation) is not bool:
            raise ValueError("supports_evaluation must be a boolean")
        self.name = validate_prompt_block_name(self.name)
        self.agents = validate_prompt_block_agents(self.agents, allow_empty=True)
        self.roles = validate_prompt_block_roles(self.roles, allow_empty=True)
        if self.roles and self.builder is not None:
            raise ValueError(
                f"Dynamic prompt block {self.name!r} cannot declare roles targeting; "
                "dynamic blocks are assigned to agents (``agents=`` defaults + per-agent "
                "prompt configs). ``roles`` is reserved for static class-kind blocks."
            )
        if self.category not in _VALID_CATEGORIES:
            raise ValueError(
                f"Invalid category {self.category!r} for block {self.name!r}. "
                f"Expected one of: {sorted(_VALID_CATEGORIES)}"
            )
        if self.scope is None:
            self.scope = "conversation"
        if self.message is None:
            self.message = default_prompt_block_message(self.scope)
        validate_prompt_block_placement(scope=self.scope, message=self.message, block_name=self.name)
        if self.cache_scope not in _VALID_CACHE_SCOPES:
            raise ValueError(
                f"Invalid cache_scope {self.cache_scope!r} for block {self.name!r}. "
                f"Expected one of: {sorted(_VALID_CACHE_SCOPES)}"
            )
        if self.agent_cache_scope not in _VALID_AGENT_CACHE_SCOPES:
            raise ValueError(
                f"Invalid agent_cache_scope {self.agent_cache_scope!r} for block {self.name!r}. "
                f"Expected one of: {sorted(_VALID_AGENT_CACHE_SCOPES)}"
            )
        self.mode = validate_prompt_mode(self.mode, default=default_prompt_block_mode(self.scope))
        self.tags = validate_prompt_tags(self.tags)
        if self.ttl is not None and (
            isinstance(self.ttl, bool) or not isinstance(self.ttl, int) or not 1 <= self.ttl <= _MAX_TTL_SEC
        ):
            raise ValueError(
                f"Invalid ttl {self.ttl!r} for block {self.name!r}. "
                f"Expected integer seconds between 1 and {_MAX_TTL_SEC}."
            )
        if self.no_cache and self.scope_key is not None:
            raise ValueError(
                f"Block {self.name!r} sets both ``no_cache=True`` and ``scope_key``. "
                "Pick one: ``no_cache`` bypasses the cache entirely, ``scope_key`` "
                "caches per-scope. Combining them has no useful meaning."
            )

    @property
    def block_type(self) -> PromptBlockType:
        return "dynamic" if self.builder is not None else "static"

    @property
    def body(self) -> str | None:
        return self.content


@dataclass(frozen=True, slots=True)
class PromptBlockCacheKey:
    tenant_id: str
    user_id: str
    agent_name: str
    block_name: str
    scope_key: str | None = None
    evaluation_scope: tuple[bool, str | None] = (False, None)
    proposed_setup_sha256: str | None = None
    user_timezone: str | None = None


def _warn_local_only_cache(*, reason: str, operation: str, detail: str, exc_info: bool = False) -> None:
    logger.warning(
        f"Prompt block cache is local-only ({operation}, {reason}): {detail}",
        event="prompt_block.cache.local_only",
        data={"reason": reason, "operation": operation},
        exc_info=exc_info,
    )


def _ordered_block_content(
    candidate_overrides: list[tuple[PromptBlockRegistration, PromptBlockDefinition | None]],
    content_by_name: dict[str, str],
) -> dict[str, str]:
    """Return built block content keyed by name, in candidate order."""
    return {
        reg.name: content_by_name[reg.name] for reg, _override in candidate_overrides if reg.name in content_by_name
    }


class PromptBlockRegistry:
    """Global registry for all prompt blocks.

    The block cache is **process-local**: it lives in ``self._cache`` as an
    in-memory dict. This means explicit context preloads only benefit subsequent
    requests that land on the **same worker** — under a round-robin load balancer,
    the first chat request on a different worker pays the cold-build cost even if
    context preload already ran elsewhere.

    The trade-off is deliberate: backing this with Redis would cross-pollinate
    tenants' contextvar state (scope allowlists, agent_id bindings) and
    require structural changes to the builder contract. For deployments that
    need cross-worker warmth, enable session affinity on the load balancer
    (e.g. ALB ``stickiness.enabled=true`` with the ``lb_cookie`` strategy).

    Cross-worker invalidation goes through Redis generation counters folded into
    each cache key. When Redis is unavailable (not configured, or a lookup or bump
    fails) the registry keeps serving with local-only cache keys and logs a
    ``prompt_block.cache.local_only`` warning: a worker can then serve its own
    entry for up to the block TTL after another worker's write.
    """

    DEFAULT_TTL_SEC = _DEFAULT_TTL_SEC
    MAX_TTL_SEC = _MAX_TTL_SEC
    MAX_CACHE_SIZE = 1200

    def __init__(self) -> None:
        self._blocks: dict[str, PromptBlockRegistration] = {}
        self._cache: dict[PromptBlockCacheKey, tuple[str, float, float]] = {}
        self._refresh_tasks: dict[PromptBlockCacheKey, asyncio.Task[None]] = {}

    def _register(self, registration: PromptBlockRegistration) -> None:
        existing = self._blocks.get(registration.name)
        if existing is not None and existing != registration:
            if _is_same_prompt_block_source(existing, registration):
                return
            existing_source = _registration_source(existing)
            incoming_source = _registration_source(registration)
            raise ValueError(
                f"Duplicate prompt block registration for {registration.name!r}. "
                f"Existing block was registered as {existing.block_type!r} "
                f"({existing_source}); the conflicting registration is "
                f"{registration.block_type!r} ({incoming_source}). Rename one or "
                "remove the conflicting registration."
            )
        self._blocks[registration.name] = registration

    def snapshot(self) -> dict[str, PromptBlockRegistration]:
        """Return a copy of the registered blocks, in registration order, for ``restore``."""
        return dict(self._blocks)

    def restore(self, blocks: Mapping[str, PromptBlockRegistration]) -> None:
        """Make the registered blocks exactly ``blocks``, in their order, dropping any registered since."""
        self._blocks = dict(blocks)

    def list(
        self,
        agent_name: str | None = None,
        *,
        role: Any = None,
        block_type: PromptBlockType | None = None,
    ) -> list[PromptBlockRegistration]:
        """Return blocks targeting ``agent_name``, optionally filtered by type.

        A block targets an agent when its ``agents`` list is empty (global) or
        contains the requested name. When ``agent_name`` is ``None``, agent
        filtering is skipped entirely — every block is returned (subject to
        the other filters).

        ``block_type`` filters to ``"static"`` (PROMPT.md / static_block) or
        ``"dynamic"`` (PROMPT.py / @prompt_block) registrations.
        """
        # Agent implementation imports register the built-in ``*_role`` static
        # blocks, so register them first: the snapshot below is then complete
        # and ``self._blocks`` is not mutated mid-iteration. Idempotent.
        from framework.agents.agent_factory import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.agent_factory
            AgentFactory,
        )

        AgentFactory.ensure_implementations_registered()
        results = []
        for reg in list(self._blocks.values()):
            if block_type is not None and reg.block_type != block_type:
                continue
            if not prompt_block_targets_runtime_agent(reg, agent_name=agent_name, role=role):
                continue
            results.append(reg)
        return results

    def get_block(self, name: str) -> PromptBlockRegistration | None:
        return self._blocks.get(name)

    def get_all_blocks(self) -> list[PromptBlockRegistration]:
        return list(self._blocks.values())

    def is_evaluation_enabled(self, name: str) -> bool:
        """Allow configured text, but require dynamic builders to declare evaluation support."""
        reg = self._blocks.get(name)
        return reg is None or reg.builder is None or reg.supports_evaluation

    def evaluation_enabled(self, blocks: Mapping[str, BlockValueT]) -> dict[str, BlockValueT]:
        """Keep the named blocks an evaluation may render."""
        return {name: value for name, value in blocks.items() if self.is_evaluation_enabled(name)}

    @staticmethod
    def _validate_cache_context_value(value: str | None, field_name: str) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError(f"{field_name} must be a string")
        if not value:
            raise ValueError(f"{field_name} cannot be empty")
        if not is_unpadded_str(value):
            raise ValueError(f"{field_name} cannot contain leading or trailing whitespace")
        return value

    def invalidate_user_cache(self, *, tenant_id: str | None = None, user_id: str | None = None) -> None:

        resolved_user_id = self._validate_cache_context_value(
            user_id if user_id is not None else get_user_id(),
            "user_id",
        )
        if not resolved_user_id:
            return
        resolved_tenant_id = (
            self._validate_cache_context_value(
                tenant_id if tenant_id is not None else get_tenant_id(),
                "tenant_id",
            )
            or "_"
        )
        stale = [k for k in self._cache if k.tenant_id == resolved_tenant_id and k.user_id == resolved_user_id]
        self._cancel_refresh_tasks(lambda k: k.tenant_id == resolved_tenant_id and k.user_id == resolved_user_id)
        for k in stale:
            self._cache.pop(k, None)
        self._schedule_distributed_invalidation(
            f"{_DISTRIBUTED_USER_INVALIDATION_PREFIX}{resolved_tenant_id}:{resolved_user_id}"
        )

    def invalidate_tenant_cache(self, tenant_id: str) -> asyncio.Task[None] | None:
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
        stale = [k for k in self._cache if k.tenant_id == tenant_id]
        self._cancel_refresh_tasks(lambda k: k.tenant_id == tenant_id)
        for k in stale:
            self._cache.pop(k, None)
        return self._schedule_distributed_invalidation(f"{_DISTRIBUTED_TENANT_INVALIDATION_PREFIX}{tenant_id}")

    def invalidate_agent_cache(self, *, tenant_id: str, agent_name: str) -> int:
        """Evict this worker's cached blocks for one agent in one tenant.

        Root-agent switching uses this before assembling the target agent's
        first turn. The cache is process-local, so clearing the entries on the
        worker handling that turn guarantees a fresh read without broadcasting
        a catalog mutation that never happened.
        """
        resolved_tenant_id = self._validate_cache_context_value(tenant_id, "tenant_id")
        resolved_agent_name = self._validate_cache_context_value(agent_name, "agent_name")
        if resolved_tenant_id is None:
            raise ValueError("tenant_id is required")
        if resolved_agent_name is None:
            raise ValueError("agent_name is required")
        stale = [
            key for key in self._cache if key.tenant_id == resolved_tenant_id and key.agent_name == resolved_agent_name
        ]
        self._cancel_refresh_tasks(
            lambda key: key.tenant_id == resolved_tenant_id and key.agent_name == resolved_agent_name
        )
        for key in stale:
            self._cache.pop(key, None)
        return len(stale)

    def invalidate_block_cache(self, name: str, *, tenant_id: str | None = None) -> int:
        """Evict cached entries for a single prompt block and return the count."""
        block_name = validate_prompt_block_name(name)
        stale: list[PromptBlockCacheKey] = []
        for key in self._cache:
            if tenant_id is not None and key.tenant_id != tenant_id:
                continue
            if key.block_name == block_name:
                stale.append(key)
        self._cancel_refresh_tasks(
            lambda k: k.block_name == block_name and (tenant_id is None or k.tenant_id == tenant_id)
        )
        for key in stale:
            self._cache.pop(key, None)
        if tenant_id is None:
            self._schedule_distributed_invalidation(f"{_DISTRIBUTED_GLOBAL_BLOCK_INVALIDATION_PREFIX}{block_name}")
        else:
            self._schedule_distributed_invalidation(f"{_DISTRIBUTED_BLOCK_INVALIDATION_PREFIX}{tenant_id}:{block_name}")
        return len(stale)

    def _cancel_refresh_tasks(self, should_cancel: Callable[[PromptBlockCacheKey], bool]) -> None:
        stale_keys = [key for key in self._refresh_tasks if should_cancel(key)]
        for key in stale_keys:
            task = self._refresh_tasks.pop(key, None)
            if task is not None and not task.done():
                task.cancel()

    @staticmethod
    def _schedule_distributed_invalidation(key: str) -> asyncio.Task[None] | None:
        async def _bump() -> None:
            try:
                redis = await redis_pool.get_shared_redis()
                if redis is None:
                    _warn_local_only_cache(reason="redis_unavailable", operation="invalidate", detail=key)
                    return
                # One MULTI so a crash between INCR and EXPIRE cannot leave a generation key without a TTL.
                async with redis.pipeline(transaction=True) as pipeline:
                    pipeline.incr(key).expire(key, _DISTRIBUTED_INVALIDATION_TTL_SEC)
                    await pipeline.execute()
            except Exception as exc:  # noqa: BLE001 — local eviction already happened
                _warn_local_only_cache(
                    reason="redis_error", operation="invalidate", detail=f"{key}: {exc}", exc_info=True
                )

        try:
            coro = _bump()
            try:
                return fire_and_forget(coro, description="prompt block distributed cache invalidation")
            except RuntimeError:
                coro.close()
                raise
        except RuntimeError:
            logger.debug("No running loop for distributed prompt block cache invalidation")

    @staticmethod
    async def _distributed_cache_keys(cache_keys: Mapping[str, PromptBlockCacheKey]) -> dict[str, PromptBlockCacheKey]:
        if not cache_keys:
            return {}

        def _decode(value: Any) -> str:
            if value is None:
                return "0"
            if isinstance(value, bytes):
                return value.decode("utf-8", errors="replace")
            return str(value)

        redis_keys: list[str] = []
        seen_redis_keys: set[str] = set()
        lookup_keys: dict[str, tuple[str, str, str, str]] = {}

        def _add_redis_key(key: str) -> None:
            if key not in seen_redis_keys:
                seen_redis_keys.add(key)
                redis_keys.append(key)

        for name, cache_key in cache_keys.items():
            tenant_key = f"{_DISTRIBUTED_TENANT_INVALIDATION_PREFIX}{cache_key.tenant_id}"
            user_key = f"{_DISTRIBUTED_USER_INVALIDATION_PREFIX}{cache_key.tenant_id}:{cache_key.user_id}"
            block_key = f"{_DISTRIBUTED_BLOCK_INVALIDATION_PREFIX}{cache_key.tenant_id}:{cache_key.block_name}"
            global_block_key = f"{_DISTRIBUTED_GLOBAL_BLOCK_INVALIDATION_PREFIX}{cache_key.block_name}"
            lookup_keys[name] = (tenant_key, user_key, block_key, global_block_key)
            for redis_key in lookup_keys[name]:
                _add_redis_key(redis_key)

        try:
            redis = await redis_pool.get_shared_redis()
            if redis is None:
                _warn_local_only_cache(reason="redis_unavailable", operation="lookup", detail=", ".join(cache_keys))
                return dict(cache_keys)
            values = await redis.mget(redis_keys)
        except Exception as exc:  # noqa: BLE001 — local cache still has normal TTL bounds
            _warn_local_only_cache(reason="redis_error", operation="lookup", detail=str(exc), exc_info=True)
            return dict(cache_keys)

        value_by_key = dict(zip(redis_keys, values, strict=True))
        distributed_keys: dict[str, PromptBlockCacheKey] = {}
        for name, cache_key in cache_keys.items():
            tenant_key, user_key, block_key, global_block_key = lookup_keys[name]
            generation = (
                f"distributed=v{_decode(value_by_key[tenant_key])}.{_decode(value_by_key[user_key])}."
                f"{_decode(value_by_key[block_key])}.{_decode(value_by_key[global_block_key])}"
            )
            scope_key = f"{cache_key.scope_key}|{generation}" if cache_key.scope_key is not None else generation
            distributed_keys[name] = replace(cache_key, scope_key=scope_key)
        return distributed_keys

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

        by_tenant: dict[str, list[tuple[PromptBlockCacheKey, tuple[str, float, float]]]] = {}
        for key, value in self._cache.items():
            by_tenant.setdefault(key.tenant_id, []).append((key, value))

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
    def _cache_key(
        reg: PromptBlockRegistration,
        agent_name: str,
        user_timezone: str | None,
    ) -> PromptBlockCacheKey | None:

        user_id = PromptBlockRegistry._validate_cache_context_value(get_user_id(), "user_id")
        if reg.cache_scope == "tenant":
            cache_user_id = "_"
        elif user_id is None:
            return None
        else:
            cache_user_id = user_id
        cache_agent_name = "_" if reg.agent_cache_scope == "shared" else agent_name
        tenant_id = resolved_tenant_name()
        if tenant_id is None:
            return None
        extra = None
        if reg.scope_key is not None:
            try:
                extra = reg.scope_key()
            except Exception as e:  # noqa: BLE001 — scope_key must not break cache reads
                logger.warning(
                    "Prompt block scope_key raised; treating as no-cache for this call",
                    event="prompt.block.scope_key_failed",
                    data={"block": reg.name, **exception_log_data(e)},
                    exc_info=True,
                )
                return None
        return PromptBlockCacheKey(
            tenant_id=tenant_id,
            user_id=cache_user_id,
            agent_name=cache_agent_name,
            block_name=reg.name,
            user_timezone=(user_timezone if reg.builder_argument == "context" else None),
            scope_key=extra or None,
            proposed_setup_sha256=proposed_setup_sha256(),
            evaluation_scope=(evaluation_prompt_active(), active_prompt_eval_environment()),
        )

    @staticmethod
    def _emit_cache_metric(event: str, block_name: str) -> None:
        """Emit a hit/miss metric for the per-block cache.

        ``event`` is one of ``"hit"`` / ``"stale"`` / ``"miss"`` /
        ``"skip_no_cache"`` / ``"skip_no_user"`` / ``"skip_signal"``.
        ``safe_increment`` keeps a telemetry outage from breaking prompt rendering.
        """
        safe_increment(
            "prompt_block_cache",
            tags=[f"event:{event}", f"block:{block_name}"],
        )

    def _schedule_cache_refresh(
        self,
        *,
        cache_key: PromptBlockCacheKey,
        reg: PromptBlockRegistration,
        agent_name: str,
        user_timezone: str | None,
    ) -> None:
        if cache_key in self._refresh_tasks:
            return

        async def _refresh() -> None:
            current_task = asyncio.current_task()
            try:
                try:
                    result = await self._run_builder_with_timeout(
                        reg, agent_name, user_timezone, timeout=PROMPT_BLOCK_BUILDER_TIMEOUT_SECONDS
                    )
                except SkipPromptBlockCache:
                    return
                except PromptBlockEmpty:
                    if self._refresh_tasks.get(cache_key) is not current_task:
                        return
                    write_now = time.monotonic()
                    self._cache[cache_key] = ("", write_now, write_now)
                    return
                if self._refresh_tasks.get(cache_key) is not current_task:
                    return
                write_now = time.monotonic()
                content, _elapsed_ms = result
                if content is not None and not isinstance(content, str):
                    raise TypeError(f"Prompt block '{reg.name}' returned {type(content).__name__}; expected str | None")
                wrapped = _wrap_prompt_block_output(reg, content, raise_on_error=False) if content else ""
                self._cache[cache_key] = (wrapped or "", write_now, write_now)
            except Exception as exc:  # noqa: BLE001 - background SWR must never break the request that served stale.
                logger.warning(
                    "Prompt block stale cache refresh failed",
                    event="prompt.block.cache_refresh_failed",
                    data={"block": reg.name, **exception_log_data(exc)},
                    exc_info=True,
                )
            finally:
                if self._refresh_tasks.get(cache_key) is current_task:
                    self._refresh_tasks.pop(cache_key, None)

        task = asyncio.create_task(_refresh(), name=f"prompt_block_cache_refresh_{reg.name}")
        self._refresh_tasks[cache_key] = task

    async def build_blocks(
        self,
        agent_name: str,
        *,
        names: list[str] | None = None,
        metadata_overrides: Mapping[str, PromptBlockDefinition] | None = None,
        user_timezone: str | None = None,
        raise_on_error: bool = False,
        message: PromptMessage | None = None,
    ) -> dict[str, str]:
        """Build the agent's dynamic prompt blocks, running builders in parallel.

        Results are cached with per-block TTL. By default, builder failures are
        logged and omitted so prompt rendering degrades gracefully; callers that
        need per-block error reporting can set ``raise_on_error=True``. A block
        that raises ``PromptBlockEmpty`` renders nothing and is never an error.
        ``message`` restricts the build to blocks placed in that message.
        """
        candidate_overrides, requested_order = self._build_candidates(
            agent_name,
            names=names,
            overrides=metadata_overrides or {},
            message=message,
        )

        if not candidate_overrides:
            return {}

        self._evict_expired()
        if requested_order is None:
            candidate_overrides.sort(key=lambda item: (prompt_block_order(item[0], item[1]), item[0].name))
        else:
            candidate_overrides.sort(key=lambda item: requested_order[item[0].name])

        content_by_name: dict[str, str] = {}
        to_build: list[tuple[PromptBlockRegistration, PromptBlockDefinition | None]] = []

        conversation_metadata = (
            get_conversation_metadata() if any(reg.snapshot for reg, _ in candidate_overrides) else {}
        )
        cache_keys = await self._candidate_cache_keys(candidate_overrides, agent_name, user_timezone)
        now = time.monotonic()

        for reg, override in candidate_overrides:
            if not self._serve_block_without_build(
                reg,
                override,
                conversation_metadata=conversation_metadata,
                cache_keys=cache_keys,
                content_by_name=content_by_name,
                now=now,
                agent_name=agent_name,
                user_timezone=user_timezone,
                raise_on_error=raise_on_error,
            ):
                to_build.append((reg, override))

        if not to_build:
            return _ordered_block_content(candidate_overrides, content_by_name)

        built = await bounded_gather(
            *(
                self._run_builder_with_timeout(
                    reg,
                    agent_name,
                    user_timezone,
                    # A caller that raises on block errors bounds the whole build with its own deadline; a per-block
                    # cap would fail that build before its deadline.
                    timeout=None if raise_on_error else PROMPT_BLOCK_BUILDER_TIMEOUT_SECONDS,
                )
                for reg, _override in to_build
            ),
            return_exceptions=True,
        )

        for (reg, override), result in zip(to_build, built, strict=True):
            self._apply_built_block(
                reg,
                override,
                result,
                cache_keys=cache_keys,
                content_by_name=content_by_name,
                raise_on_error=raise_on_error,
            )

        self._evict_expired()
        self._evict_if_oversized()
        return _ordered_block_content(candidate_overrides, content_by_name)

    def _build_candidates(
        self,
        agent_name: str,
        *,
        names: list[str] | None,
        overrides: Mapping[str, PromptBlockDefinition],
        message: PromptMessage | None,
    ) -> tuple[list[tuple[PromptBlockRegistration, PromptBlockDefinition | None]], dict[str, int] | None]:
        """Select the dynamic blocks to build and the caller's requested order, if any."""
        candidates = self.list(
            None if overrides else agent_name,
            block_type="dynamic",
        )
        candidate_overrides: list[tuple[PromptBlockRegistration, PromptBlockDefinition | None]] = (
            prompt_block_registrations_with_overrides(
                agent_name=agent_name,
                registrations=candidates,
                overrides=overrides,
            )
            if overrides
            else [(reg, None) for reg in candidates]
        )
        if evaluation_prompt_active():
            candidate_overrides = [(reg, override) for reg, override in candidate_overrides if reg.supports_evaluation]
        if message is not None:
            candidate_overrides = [
                (reg, override)
                for reg, override in candidate_overrides
                if registration_placement(reg, override).message == message
            ]
        requested_order: dict[str, int] | None = None
        if names is not None:
            requested_order = {name: index for index, name in enumerate(names)}
            name_set = set(names)
            candidate_overrides = [(reg, override) for reg, override in candidate_overrides if reg.name in name_set]
        return candidate_overrides, requested_order

    async def _candidate_cache_keys(
        self,
        candidate_overrides: list[tuple[PromptBlockRegistration, PromptBlockDefinition | None]],
        agent_name: str,
        user_timezone: str | None,
    ) -> dict[str, PromptBlockCacheKey | None]:
        """Resolve cache keys for cacheable candidates; uncacheable blocks have no entry."""
        cache_keys: dict[str, PromptBlockCacheKey | None] = {}
        local_cache_keys: dict[str, PromptBlockCacheKey] = {}
        for reg, override in candidate_overrides:
            effective_mode = registration_placement(reg, override).mode
            if reg.snapshot or reg.no_cache or effective_mode == "real_time":
                continue
            cache_key = self._cache_key(reg, agent_name, user_timezone)
            if cache_key is None:
                cache_keys[reg.name] = None
                continue
            local_cache_keys[reg.name] = cache_key

        if local_cache_keys:
            cache_keys.update(await self._distributed_cache_keys(local_cache_keys))
        return cache_keys

    def _serve_block_without_build(
        self,
        reg: PromptBlockRegistration,
        override: PromptBlockDefinition | None,
        *,
        conversation_metadata: Mapping[str, Any],
        cache_keys: dict[str, PromptBlockCacheKey | None],
        content_by_name: dict[str, str],
        now: float,
        agent_name: str,
        user_timezone: str | None,
        raise_on_error: bool,
    ) -> bool:
        """Serve a block from its override body, snapshot or cache; return False when it must be built."""
        if override is not None and override.body is not None and override.body.strip():
            wrapped = _wrap_prompt_block_output(reg, override.body, raise_on_error=raise_on_error)
            if wrapped:
                content_by_name[reg.name] = wrapped
            return True

        snapshot_key = reg.snapshot_metadata_key
        if snapshot_key is not None and snapshot_key in conversation_metadata:
            stored = conversation_metadata[snapshot_key]
            if not isinstance(stored, str) or not stored or stored != stored.strip():
                raise PromptBlockContractError(f"Invalid stored conversation snapshot for {reg.name!r}")
            content_by_name[reg.name] = stored
            return True

        effective_mode = registration_placement(reg, override).mode
        if reg.snapshot or reg.no_cache or effective_mode == "real_time":
            self._emit_cache_metric("skip_no_cache", reg.name)
            return False

        cache_key = cache_keys.get(reg.name)
        cache_keys[reg.name] = cache_key
        if not cache_key:
            self._emit_cache_metric("skip_no_user", reg.name)
            return False
        if self._serve_block_from_cache(
            reg,
            override,
            cache_key,
            content_by_name=content_by_name,
            now=now,
            agent_name=agent_name,
            user_timezone=user_timezone,
            raise_on_error=raise_on_error,
        ):
            return True
        self._emit_cache_metric("miss", reg.name)
        return False

    def _serve_block_from_cache(
        self,
        reg: PromptBlockRegistration,
        override: PromptBlockDefinition | None,
        cache_key: PromptBlockCacheKey,
        *,
        content_by_name: dict[str, str],
        now: float,
        agent_name: str,
        user_timezone: str | None,
        raise_on_error: bool,
    ) -> bool:
        """Serve a fresh or stale-while-revalidate cache entry; return False on a miss."""
        cached = self._cache.get(cache_key)
        if cached is None:
            return False
        content, write_ts, _ = cached
        effective_ttl = prompt_block_ttl(reg, override)
        block_ttl = effective_ttl if effective_ttl is not None else self.DEFAULT_TTL_SEC
        if now - write_ts < block_ttl:
            self._cache[cache_key] = (content, write_ts, now)
            self._emit_cache_metric("hit", reg.name)
            if content:
                content_by_name[reg.name] = content
            return True
        if not raise_on_error and now - write_ts < 2 * block_ttl:
            self._cache[cache_key] = (content, write_ts, now)
            self._schedule_cache_refresh(
                cache_key=cache_key,
                reg=reg,
                agent_name=agent_name,
                user_timezone=user_timezone,
            )
            self._emit_cache_metric("stale", reg.name)
            if content:
                content_by_name[reg.name] = content
            return True
        return False

    def _apply_built_block(
        self,
        reg: PromptBlockRegistration,
        override: PromptBlockDefinition | None,
        result: Any,
        *,
        cache_keys: dict[str, PromptBlockCacheKey | None],
        content_by_name: dict[str, str],
        raise_on_error: bool,
    ) -> None:
        """Record one builder result: wrap and cache its content, or handle its skip, empty or failure signal."""
        if isinstance(result, SkipPromptBlockCache):
            if raise_on_error:
                raise PromptBlockContractError(
                    f"Prompt block {reg.name!r} is temporarily unavailable: {result.reason}"
                ) from result
            self._emit_cache_metric("skip_signal", reg.name)
            if isinstance(result.content, str) and result.content.strip():
                wrapped = _wrap_prompt_block_output(reg, result.content, raise_on_error=raise_on_error)
                if wrapped:
                    content_by_name[reg.name] = wrapped
            return
        if isinstance(result, PromptBlockEmpty):
            # Treat the block as omitted from the rendered prompt. Cacheable
            # blocks still write an empty entry so the next request can
            # short-circuit before re-running the builder.
            cache_key = cache_keys.get(reg.name)
            if cache_key:
                write_now = time.monotonic()
                self._cache[cache_key] = ("", write_now, write_now)
            return
        if isinstance(result, BaseException):
            if raise_on_error:
                raise result
            if isinstance(result, TimeoutError):
                logger.warning(
                    f"Prompt block '{reg.name}' timed out after {PROMPT_BLOCK_BUILDER_TIMEOUT_SECONDS:.1f}s",
                    event="prompt.block.timeout",
                )
            else:
                logger.warning(f"Prompt block '{reg.name}' failed: {result}", event="prompt.block.failed")
            return
        content, _ = result
        if content is not None and not isinstance(content, str):
            if raise_on_error:
                raise TypeError(f"Prompt block '{reg.name}' returned {type(content).__name__}; expected str | None")
            logger.warning(
                f"Prompt block '{reg.name}' returned non-string content; omitting block",
                event="prompt.block.non_string",
            )
            return
        effective_mode = registration_placement(reg, override).mode
        if reg.snapshot or reg.no_cache or effective_mode == "real_time":
            if isinstance(content, str) and content.strip():
                wrapped = _wrap_prompt_block_output(reg, content, raise_on_error=raise_on_error)
                if wrapped:
                    content_by_name[reg.name] = wrapped
            return
        cache_key = cache_keys.get(reg.name)
        if isinstance(content, str) and content.strip():
            stripped = _wrap_prompt_block_output(reg, content, raise_on_error=raise_on_error)
            if not stripped:
                return
            content_by_name[reg.name] = stripped
            if cache_key:
                write_now = time.monotonic()
                self._cache[cache_key] = (stripped, write_now, write_now)
        elif cache_key:
            write_now = time.monotonic()
            self._cache[cache_key] = ("", write_now, write_now)

    @staticmethod
    async def _run_builder_with_timeout(
        reg: PromptBlockRegistration,
        agent_name: str,
        user_timezone: str | None,
        *,
        timeout: float | None,  # noqa: ASYNC109  # ASYNC-1[owned-deadline]: the function enforces this deadline itself
    ) -> tuple[str | None, float]:
        return await asyncio.wait_for(
            PromptBlockRegistry._run_builder_timed(reg, agent_name, user_timezone),
            timeout=timeout,
        )

    @staticmethod
    async def _run_builder_timed(
        reg: PromptBlockRegistration,
        agent_name: str,
        user_timezone: str | None,
    ) -> tuple[str | None, float]:
        assert reg.builder is not None
        start = time.perf_counter()
        try:
            with prompt_block_name_context(reg.name), prompt_database_reads():
                content = await reg.render(agent_name, user_timezone)
        finally:
            elapsed_ms = (time.perf_counter() - start) * 1000
            safe_histogram(
                "prompt_block_build_duration_ms", elapsed_ms, tags=[f"block:{reg.name}", f"agent:{agent_name}"]
            )
        return content, elapsed_ms


prompt_block_registry = PromptBlockRegistry()


def _wrap_prompt_block_output(
    reg: PromptBlockRegistration,
    content: str | None,
    *,
    raise_on_error: bool,
) -> str:
    try:
        return wrap_prompt_block(reg.name, content)
    except ValueError:
        if raise_on_error:
            raise
        logger.warning(
            f"Prompt block '{reg.name}' output failed validation; omitting block",
            event="prompt.block.validation_failed",
            exc_info=True,
        )
        return ""


def _registration_source(reg: PromptBlockRegistration) -> str:
    """Return a short ``path:line`` description of where ``reg`` was registered.

    Used in collision error messages so authors see both source locations and
    can fix the duplicate without grepping the codebase.
    """
    fn = reg.builder
    if fn is None:
        return f"static content, {len(reg.content or '')} chars"
    try:
        path = inspect.getsourcefile(fn) or "<unknown>"
        line = getattr(getattr(fn, "__code__", None), "co_firstlineno", "?")
    except TypeError:
        return "<unknown source>"
    return f"{path}:{line}"


def _is_same_prompt_block_source(existing: PromptBlockRegistration, incoming: PromptBlockRegistration) -> bool:
    """Return True for idempotent re-imports of the same prompt block source."""
    if not _same_callable_source(existing.builder, incoming.builder):
        return False
    if not _same_callable_source(existing.scope_key, incoming.scope_key):
        return False
    return all(
        getattr(existing, item.name) == getattr(incoming, item.name)
        for item in fields(PromptBlockRegistration)
        if item.compare and item.name not in {"builder", "scope_key"}
    )


def _same_callable_source(left: Callable[..., Any] | None, right: Callable[..., Any] | None) -> bool:
    if left is None or right is None:
        return left is right
    left_path = inspect.getsourcefile(left)
    right_path = inspect.getsourcefile(right)
    if not left_path or not right_path or left_path != right_path:
        return False
    left_code = getattr(left, "__code__", None)
    right_code = getattr(right, "__code__", None)
    return getattr(left, "__qualname__", None) == getattr(right, "__qualname__", None) and getattr(
        left_code, "co_firstlineno", None
    ) == getattr(right_code, "co_firstlineno", None)


def invalidate_user_prompt_block_cache(*, tenant_id: str | None = None, user_id: str | None = None) -> None:
    prompt_block_registry.invalidate_user_cache(tenant_id=tenant_id, user_id=user_id)


def invalidate_tenant_prompt_block_cache(tenant_id: str) -> asyncio.Task[None] | None:
    """Evict every cached prompt block for ``tenant_id`` across all users.

    Use after catalog mutations (skill / artifact-type / KB assignments).
    See ``PromptBlockRegistry.invalidate_tenant_cache`` for rationale on why
    ``tenant_id`` is required (vs. reading from a contextvar).
    """
    return prompt_block_registry.invalidate_tenant_cache(tenant_id)


def invalidate_prompt_block_cache(name: str, *, tenant_id: str | None = None) -> int:
    """Evict cached entries for one prompt block."""
    return prompt_block_registry.invalidate_block_cache(name, tenant_id=tenant_id)


def static_block(
    name: str,
    content: str,
    *,
    agents: list[str] | None = None,
    roles: list[str] | None = None,
    category: Category = "core",
    order: int | None = None,
    description: str = "",
    default_enabled: bool = True,
    direct_only: bool = False,
) -> str:
    """Register a static prompt block and return the content string.

    Self-registering: importing the module triggers registration.
    The returned string is the same content passed in, so block
    constants remain importable (``SOUL = static_block(...)``).

    ``agents`` accepts exact agent names as ``list[str] | None``. ``roles``
    accepts exact :class:`ExecutionType` values such as ``"sub_agent"``.
    Omit both to target all agents. ``default_enabled=False`` keeps the block
    registered and catalog-visible but out of every default composition; a
    prompt config that explicitly lists it still renders it.
    ``direct_only=True`` renders the block only at DIRECT invocation position;
    the runtime suppresses it when the agent runs as a delegate.

    Usage::

        from framework.prompts.block_registry import static_block

        CITATIONS = static_block(
            "citations",
            \"\"\"Cite inline each time a distinct source is referenced...\"\"\",
            agents=["MainAgent"],
            category="capabilities",
            order=87,
        )
    """
    prompt_block_registry._register(
        PromptBlockRegistration(
            name=name,
            description=description,
            agents=validate_prompt_block_agents(agents),
            roles=validate_prompt_block_roles(roles),
            content=content,
            category=category,
            configurable=True,
            default_enabled=default_enabled,
            direct_only=direct_only,
            order=order,
            message="system",
            mode="cached",
            scope="conversation",
        )
    )
    return content


def prompt_block(
    name: str | None = None,
    *,
    agents: list[str] | None = None,
    ttl: int | None = None,
    category: Category = "context",
    order: int | None = None,
    message: PromptMessage | None = None,
    mode: PromptMode | None = None,
    scope: PromptScope | None = None,
    tags: list[str] | tuple[str, ...] | None = None,
    description: str | None = None,
    no_cache: bool = False,
    scope_key: ScopeKeyGetter | None = None,
    configurable: bool = False,
    cache_scope: PromptBlockCacheScope = "user",
    agent_cache_scope: PromptBlockAgentCacheScope = "agent",
    supports_evaluation: bool = False,
    snapshot: Literal["conversation_start"] | None = None,
) -> Callable[[BlockBuilder], BlockBuilder]:
    """Decorator to register an async function as a prompt block.

    ``name`` is the canonical block identifier. When omitted, discovery uses
    the ``prompts/dynamic/<name>/PROMPT.py`` folder name; direct imports fall
    back to the decorated function name.

    ``agents`` accepts exact agent names as ``list[str] | None``. Omit it to
    target all agents. For ``configurable=True`` blocks the list is the
    code-agent default assignment: user-created agents (no code
    implementation) may always be assigned the block, and per-agent prompt
    configs own the durable selection.

    New context-aware builders accept ``ctx: PromptContext``. Existing v1 builders
    can also accept an agent name or no arguments.

    ``no_cache=True`` skips the per-block TTL cache so per-call request state
    (e.g. scope contextvars) is always reflected in the rendered output.

    ``configurable=True`` surfaces the block in the prompt configuration UI
    so admins can toggle it per-agent.

    ``supports_evaluation=True`` opts a builder into candidate and judge prompts.
    It must use only assigned capability metadata or controlled evaluation
    context, without human profile, personal memory, or live business reads.

    ``agent_cache_scope="shared"`` lets explicitly safe user/request-scoped
    builders reuse one cache entry across agents in the same tenant/user/scope.
    Keep the default ``"agent"`` for builders that depend on agent identity,
    agent-scoped memory, assigned catalogs, or per-agent permissions.

    Usage::

        @prompt_block(scope="conversation", tags=["crm", "context"], ttl=1800)
        async def company_context(ctx: PromptContext) -> str:
            ...
    """
    explicit_name = validate_prompt_block_name(name) if name is not None else None
    validated_agents = validate_prompt_block_agents(agents)

    if snapshot not in (None, "conversation_start"):
        raise PromptBlockContractError(f"Invalid prompt snapshot mode {snapshot!r}")

    def decorator(fn: BlockBuilder) -> BlockBuilder:
        resolved = validate_prompt_block_name(explicit_name or _current_prompt_block_name.get() or fn.__name__)
        if not inspect.iscoroutinefunction(fn):
            raise TypeError(
                f"@prompt_block(name={resolved!r}) must decorate an async function. "
                "Static content belongs in PROMPT.md or static_block(...)."
            )
        registration = PromptBlockRegistration(
            name=resolved,
            agents=validated_agents,
            builder=fn,
            ttl=ttl,
            category=category,
            order=order,
            message=message,
            mode=mode,
            scope=scope,
            tags=[] if tags is None else list(tags),
            description=description if description is not None else inspect.getdoc(fn) or "",
            no_cache=no_cache,
            scope_key=scope_key,
            configurable=configurable,
            cache_scope=cache_scope,
            agent_cache_scope=agent_cache_scope,
            supports_evaluation=supports_evaluation,
            snapshot=snapshot,
        )
        prompt_block_registry._register(registration)
        return fn

    return decorator

# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
"""System prompt building, personalization, reminders, and datetime injection."""

import asyncio
from datetime import datetime, timezone
from functools import cached_property
from html import escape
import json
import time
from typing import Any

from framework.agents._models import RuntimeContextInvariants
from framework.agents.history_rebuilder import wrap_user_content_with_sent_at_anchor
from framework.context.tool_context import (
    bind_client_capabilities_from_request_context,
    bind_resource_scopes_from_request_context,
)
from framework.execution.runtime_context import RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import (
    ACTIVE_TURN_RUNTIME_CONTEXT_KEY,
    SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY,
    USER_TURN_STARTED_AT_KEY,
    ExecutionType,
    MessageRole,
    normalize_role,
)
from framework.models.executable import ExecutionContext
from framework.personalization import (
    normalize_style,
    normalize_verbosity,
    normalize_voice,
    response_preference_lines,
)
from framework.prompts import PromptBuilder, build_prompt
from framework.prompts.agent_blocks import (
    get_agent_blocks_with_overrides,
    get_agent_static_content_overrides,
)
from framework.prompts.block_registry import prompt_block_registry
from framework.prompts.builder import Prompt
from framework.prompts.catalog import build_prompt_block_catalog, project_prompt_block_ids
from framework.prompts.configuration import CUSTOM_INSTRUCTIONS_BLOCK_ID, block_ids_with_custom_instructions
from framework.prompts.db_blocks import (
    PromptBlockRowsLoadError,
    filter_db_prompt_blocks_for_agent,
    load_db_prompt_blocks,
    registered_prompt_block_overrides,
    runtime_db_prompt_blocks,
)
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.runtime_blocks import (
    PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS,
    RUNTIME_USER_CONTEXT_BLOCK_KEYS,
    add_prompt_block_groups_to_request_context,
    compose_user_content_with_runtime_context,
    configured_dynamic_block_names,
    route_prompt_blocks,
    route_registered_prompt_blocks,
)
from framework.prompts.system_context import wrap_system_context
from framework.prompts.user_templates import (
    render_prompt_block_templates,
    render_runtime_prompt_block_bodies,
)
from framework.utils.datetime_utils import format_datetime_block

logger = get_logger()

_SNAPSHOT_MISSING = object()
_TENANT_CACHEABLE_SYSTEM_BLOCK_ORDER = (
    "available_artifacts",
    "available_skills",
    "background_delegation",
)
_TENANT_CACHEABLE_SYSTEM_BLOCK_KEYS = frozenset(_TENANT_CACHEABLE_SYSTEM_BLOCK_ORDER)
# available_knowledge_bases is intentionally excluded: its read policy can
# differ by user/admin, so it belongs after the tenant-shared breakpoint.
_MUTABLE_USER_MEMORY_BLOCK_KEYS = frozenset({"user_memory", "user_memory_delta"})


def _joined_offset(parts: list[str], count: int) -> int:
    return len("\n\n".join(parts[:count]))


_SUB_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS = 2.0
_ROOT_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS = 2.0


def _has_static_prompt_block_overrides(prompt_block_overrides: dict[str, dict[str, Any]] | None) -> bool:
    if prompt_block_overrides is None:
        return False
    return any(
        isinstance(override, dict) and override.get("type") == "static" for override in prompt_block_overrides.values()
    )


def _append_custom_instructions_to_base_prompt(base_prompt: str, custom_instructions: str | None) -> str:
    if not custom_instructions:
        return base_prompt

    prompt = Prompt()
    prompt.add(base_prompt)
    prompt.add_block(CUSTOM_INSTRUCTIONS_BLOCK_ID, custom_instructions)
    return prompt.render()


class PromptMixin:
    """Mixin providing system prompt construction and injection for Agent."""

    @property
    def _prompt_authority(self) -> str:
        return getattr(self.config, "prompt_authority", "legacy")

    @cached_property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        if self.config.system_prompt:
            return _append_custom_instructions_to_base_prompt(
                self.config.system_prompt,
                self.config.custom_instructions,
            )

        result = build_prompt(
            agent_name=self.name,
            role=self.role,
            custom_instructions=self.config.custom_instructions,
        )
        return result.prompt

    def _get_runtime_prompt_configuration(self, request_context: RuntimeContext | None) -> dict[str, Any] | None:
        """Resolve per-request prompt configuration by canonical agent ID key."""
        if request_context is None:
            return None

        if not isinstance(self._db_agent_id, str) or not self._db_agent_id:
            return None

        return request_context.prompt_config_for(self._db_agent_id)

    _CONFIGURED_PROMPT_CACHE_TTL_SEC = 600  # 10 minutes

    def _build_configured_system_prompt(
        self,
        prompt_config: dict[str, Any],
        *,
        prompt_block_overrides: dict[str, dict[str, Any]] | None = None,
        db_prompt_blocks: list[dict[str, Any]] | None = None,
    ) -> str | None:
        """Build a runtime prompt from stored prompt configuration."""
        block_ids = prompt_config.get("block_ids")
        if not isinstance(block_ids, list):
            raise PromptBlockContractError("Block-authority prompt config block_ids must be a list")
        blocks_authority = self._prompt_authority == "blocks"
        custom_instructions = prompt_config.get("custom_instructions")
        if blocks_authority and custom_instructions is not None:
            raise PromptBlockContractError("Block-authority prompt configs cannot contain virtual custom instructions")
        custom_instruction_text: str | None = None
        if not blocks_authority:
            if isinstance(custom_instructions, str):
                custom_instruction_text = custom_instructions
            elif isinstance(self.config.custom_instructions, str):
                custom_instruction_text = self.config.custom_instructions
            block_ids = block_ids_with_custom_instructions(block_ids, custom_instruction_text)
        catalog = build_prompt_block_catalog(
            agent_name=self.name,
            role=self.role,
            prompt_block_overrides=prompt_block_overrides,
            db_prompt_blocks=db_prompt_blocks,
        )
        effective_block_ids = (
            project_prompt_block_ids(catalog, block_ids)
            if blocks_authority
            else [block_id for block_id in block_ids if block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID]
        )
        static_block_ids = [
            block_id
            for block_id in effective_block_ids
            if ((reg := prompt_block_registry.get_block(block_id)) is not None and reg.block_type == "static")
            or (
                isinstance((prompt_block_overrides or {}).get(block_id), dict)
                and (prompt_block_overrides or {})[block_id].get("type") == "static"
            )
        ]
        if not blocks_authority and CUSTOM_INSTRUCTIONS_BLOCK_ID in block_ids:
            custom_index = block_ids.index(CUSTOM_INSTRUCTIONS_BLOCK_ID)
            insertion_index = sum(
                1
                for block_id in block_ids[:custom_index]
                if block_id in static_block_ids and block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID
            )
            static_block_ids.insert(insertion_index, CUSTOM_INSTRUCTIONS_BLOCK_ID)
        static_overrides = get_agent_static_content_overrides(
            self.name,
            role=self.role,
            prompt_block_overrides=prompt_block_overrides,
        )
        allowed_static_block_ids = set(
            get_agent_blocks_with_overrides(
                self.name,
                role=self.role,
                prompt_block_overrides=prompt_block_overrides,
            )
        )
        if not blocks_authority:
            allowed_static_block_ids.add(CUSTOM_INSTRUCTIONS_BLOCK_ID)
        allowed_static_block_ids.update(
            block_id
            for block_id, override in (prompt_block_overrides or {}).items()
            if isinstance(override, dict) and override.get("type") == "static"
        )
        unavailable_static_block_ids = [
            block_id for block_id in static_block_ids if block_id not in allowed_static_block_ids
        ]
        if unavailable_static_block_ids:
            if blocks_authority:
                raise PromptBlockContractError(
                    f"Configured static prompt blocks are unavailable for {self.name!r}: {unavailable_static_block_ids}"
                )
            # Legacy-authority configs are migration-backfilled verbatim and
            # never re-seeded, so stale selections degrade to the default
            # prompt instead of failing the turn.
            logger.warning(
                "Configured static prompt blocks are unavailable; using default prompt",
                event="prompt_blocks.static_selection_unavailable",
                data={"agent_name": self.name, "block_names": unavailable_static_block_ids},
            )
            return None

        # Cache only on fields that affect the static base prompt; dynamic
        # block selections are rendered separately per request.
        cache_key_payload: dict[str, Any] = {
            "custom_instructions": custom_instruction_text,
            "static_block_ids": static_block_ids,
        }
        if static_overrides:
            cache_key_payload["static_content_overrides"] = static_overrides
        cache_key = json.dumps(cache_key_payload, sort_keys=True)
        now = time.monotonic()
        cached = self._configured_prompt_cache.get(cache_key)
        if cached is not None:
            content, write_ts = cached
            if now - write_ts < self._CONFIGURED_PROMPT_CACHE_TTL_SEC:
                # LRU touch so eviction targets least-recently-used
                self._configured_prompt_cache.move_to_end(cache_key)
                return content
            # Expired — drop and rebuild.
            self._configured_prompt_cache.pop(cache_key, None)

        try:
            builder = PromptBuilder(self.name, role=self.role)
            if prompt_block_overrides:
                builder.add_db_static_blocks(prompt_block_overrides)
                builder.set_enabled_blocks(static_block_ids, load_missing_known_blocks=True)
            else:
                builder.set_enabled_blocks(static_block_ids)
            if static_overrides:
                builder.set_block_contents(static_overrides)

            if custom_instruction_text is not None:
                builder.set_custom_instructions(custom_instruction_text)

            result = builder.build()
            if len(self._configured_prompt_cache) >= 100:
                self._configured_prompt_cache.popitem(last=False)  # Evict LRU
            self._configured_prompt_cache[cache_key] = (result.prompt, now)
            return result.prompt
        except (ValueError, TypeError, RuntimeError) as exc:
            raise PromptBlockContractError(
                f"Failed to build configured system prompt for {self.name!r}: {exc}"
            ) from exc

    def _build_default_system_prompt_with_overrides(
        self,
        prompt_block_overrides: dict[str, dict[str, Any]] | None,
    ) -> str | None:
        if not _has_static_prompt_block_overrides(prompt_block_overrides):
            return None
        static_overrides = get_agent_static_content_overrides(
            self.name,
            role=self.role,
            prompt_block_overrides=prompt_block_overrides,
        )
        try:
            static_block_ids = get_agent_blocks_with_overrides(
                self.name,
                role=self.role,
                prompt_block_overrides=prompt_block_overrides,
            )
            builder = PromptBuilder(self.name, role=self.role)
            # DB-only static blocks must enter the same builder as registered
            # blocks. Passing them only as ``block_overrides`` makes
            # ``build_prompt`` silently ignore the unknown IDs and drops a
            # tenant-created block from the default composition.
            builder.add_db_static_blocks(prompt_block_overrides or {})
            custom_instructions = self.config.custom_instructions if self._prompt_authority != "blocks" else None
            selected_block_ids = block_ids_with_custom_instructions(static_block_ids, custom_instructions)
            builder.set_enabled_blocks(selected_block_ids, load_missing_known_blocks=True)
            builder.set_block_contents(static_overrides)
            builder.set_custom_instructions(custom_instructions)
            return builder.build().prompt
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to build default system prompt overrides for '{self.name}': {e}")
            return None

    def _build_system_messages(self, *, request_context: RuntimeContext | None) -> list[dict[str, Any]]:
        """Build a single system message combining agent prompt and session context.

        Uses one system message to satisfy provider requirements (Anthropic only
        supports a single system parameter). ``content`` is a plain joined string
        for every consumer. When the system prompt has both an agent-static
        prefix and a per-user session-static remainder, the message also carries
        a ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar: one or more character
        offsets where stable prefixes end within ``content``. The Anthropic
        cache helper is the sole reader — it splits ``content`` at those offsets
        so the agent-static prefix and tenant-static catalog prefix become cached
        blocks while per-user identity/memory stays outside them. The sidecar is
        omitted when there is no real split point (a single segment or empty),
        and every dispatch path strips it before the provider call, so no
        consumer ever has to handle it.

        Layer 1 (agent static): base prompt blocks, custom instructions
        Layer 2 (session static): tenant catalogs, user identity, personalization, runtime blocks
        Layer 3 (turn ephemeral): datetime -- injected on the user message, not here
        """
        prompt_config = self._get_runtime_prompt_configuration(request_context)
        prompt_block_overrides = request_context.prompt_block_overrides if request_context is not None else None
        db_prompt_blocks = (
            filter_db_prompt_blocks_for_agent(
                request_context.db_prompt_block_rows,
                self.name,
                owner_agent_id=self._db_agent_id,
                include_disabled=True,
                include_all_dynamic_overrides=False,
            )
            if request_context is not None
            else []
        )
        configured_prompt = (
            self._build_configured_system_prompt(
                prompt_config,
                prompt_block_overrides=prompt_block_overrides,
                db_prompt_blocks=db_prompt_blocks,
            )
            if prompt_config is not None
            else None
        )
        system_prompt_override = request_context.system_prompt_override if request_context is not None else None
        if isinstance(system_prompt_override, str):
            base_prompt = system_prompt_override
        elif configured_prompt is not None:
            base_prompt = configured_prompt
        elif self._prompt_authority == "blocks":
            default_prompt = self._build_default_system_prompt_with_overrides(prompt_block_overrides)
            base_prompt = (
                default_prompt
                if default_prompt is not None
                else build_prompt(agent_name=self.name, role=self.role, custom_instructions=None).prompt
            )
        else:
            default_prompt = self._build_default_system_prompt_with_overrides(prompt_block_overrides)
            base_prompt = default_prompt if default_prompt is not None else self.system_prompt

        agent_static = base_prompt if base_prompt.strip() else ""

        tenant_static_parts, user_session_parts = self._build_session_context_parts(request_context)
        session_parts = [*tenant_static_parts, *user_session_parts]

        agent_response_preferences = self._build_agent_response_preferences_block(request_context)
        if agent_response_preferences:
            session_parts.append(agent_response_preferences)

        if self.role == ExecutionType.SUB_AGENT and self.config.max_turns:
            session_parts.append(
                f"You have a limit of {self.config.max_turns} tool-calling turns per invocation. Plan accordingly."
            )
        if self.role == ExecutionType.SUB_AGENT:
            session_parts.append(
                "If the parent agent sends you a message while you are working in the background, treat it as live "
                "parent feedback. Answer briefly when helpful, incorporate any new instruction, then continue the "
                "original delegated task unless the parent explicitly changes, cancels, or completes it."
            )

        parts: list[str] = [agent_static] if agent_static else []
        parts.extend(session_parts)
        content = "\n\n".join(parts)

        message: dict[str, Any] = {"role": MessageRole.SYSTEM, "content": content}
        cache_offsets: list[int] = []
        if agent_static and session_parts:
            cache_offsets.append(len(agent_static))
        if tenant_static_parts and user_session_parts:
            tenant_prefix_part_count = (1 if agent_static else 0) + len(tenant_static_parts)
            # If agent_static is empty, parts starts with tenant_static_parts,
            # so this still points after the tenant prefix. The user-session
            # guard above keeps this from becoming an end-of-content offset.
            cache_offsets.append(_joined_offset(parts, tenant_prefix_part_count))
        # End-of-content offsets would produce an empty volatile suffix, so they
        # are not useful split points.
        cache_offsets = [offset for offset in cache_offsets if 0 < offset < len(content)]
        if cache_offsets:
            message[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] = (
                cache_offsets[0] if len(cache_offsets) == 1 else tuple(cache_offsets)
            )

        return [message]

    def _build_agent_response_preferences_block(self, request_context: RuntimeContext | None) -> str | None:
        """Render the agent's own response defaults.

        Response shaping (voice / style / verbosity) is agent-owned: the
        agent's configuration is the single source, optionally overridden for
        one call through private request context. User settings carry only
        identity context (the ``about_user`` block).
        """
        overrides = request_context.agent_response_preferences if request_context is not None else {}

        voice = normalize_voice(overrides.get("voice", self.config.voice))
        style = normalize_style(overrides.get("style", self.config.style))
        verbosity = normalize_verbosity(overrides.get("verbosity", self.config.verbosity))
        preference_lines = response_preference_lines(
            voice=voice,
            style=style,
            verbosity=verbosity,
            include_default_verbosity="verbosity" in self.config.model_fields_set,
        )
        if not preference_lines:
            return None

        lines = [
            "<response_preferences>",
            "Follow these response defaults naturally and silently. Do not mention them explicitly.",
        ]
        lines.extend(preference_lines)
        lines.append("</response_preferences>")
        return "\n".join(lines)

    def _should_include_datetime(self, request_context: RuntimeContext | None) -> bool:
        if request_context is not None and request_context.include_datetime is not None:
            return request_context.include_datetime

        if isinstance(self._include_datetime, bool):
            return self._include_datetime

        self._include_datetime = True
        return True

    def _build_datetime_context_block_or_none(self, request_context: RuntimeContext | None) -> str | None:
        enabled = self._should_include_datetime(request_context)
        if not enabled:
            return None

        return self._build_runtime_context_block_or_none(
            "datetime", self._build_datetime_context_block, request_context
        )

    async def _prepare_request_context(
        self, request_context: RuntimeContext | None, context: ExecutionContext
    ) -> RuntimeContext:
        """Prepare per-request prompt context before LLM execution.

        Builds all dynamic prompt blocks for this agent from the unified
        prompt block registry. Blocks are cached per-agent per-execution and
        reused within the same tool-call loop so sub-agents get their own
        snapshot.
        """
        prepare_start = time.perf_counter()
        ctx = request_context.copy() if request_context is not None else RuntimeContext()
        if context.parent_call_id:
            ctx.strip_prepared_prompt_state()
        bind_client_capabilities_from_request_context(ctx)
        bind_resource_scopes_from_request_context(ctx)
        ctx.replace_runtime_prompt_blocks(ctx.runtime_prompt_blocks)
        blocks = dict(ctx.runtime_prompt_blocks)
        prepared_runtime_prompt_block_names: list[str] = []

        cache_hit = False
        prompt_config = self._get_runtime_prompt_configuration(ctx)
        prompt_block_overrides = ctx.prompt_block_overrides
        agent_db_prompt_blocks = filter_db_prompt_blocks_for_agent(
            ctx.db_prompt_block_rows,
            self.name,
            owner_agent_id=self._db_agent_id,
            include_disabled=True,
            include_all_dynamic_overrides=False,
        )
        # Root chat preparation has already rendered and merged the exact
        # configured runtime groups before persisting the turn input. Keep
        # those groups as the single source for the ensuing LLM call; building
        # them again here would duplicate user prefixes/reminders and could
        # reorder registered and DB-only blocks. A sub-agent strips the
        # parent's prepared names above and therefore still builds its own
        # scoped composition below.
        if self.role != ExecutionType.SUB_AGENT and ctx.prepared_runtime_prompt_block_names:
            ctx.set_context_blocks_injected(list(ctx.runtime_prompt_blocks.keys()))
            return ctx
        try:
            all_snapshots = ctx.context_snapshots

            snapshot_key = self._db_agent_id if isinstance(self._db_agent_id, str) and self._db_agent_id else self.name
            snapshot = all_snapshots.get(snapshot_key, _SNAPSHOT_MISSING)
            if snapshot is _SNAPSHOT_MISSING and snapshot_key != self.name:
                snapshot = all_snapshots.get(self.name, _SNAPSHOT_MISSING)
            agent_prompt_block_overrides = prompt_block_overrides
            if snapshot is _SNAPSHOT_MISSING and self.role == ExecutionType.SUB_AGENT:
                if ctx.db_prompt_block_rows:
                    db_prompt_blocks = agent_db_prompt_blocks
                else:
                    db_prompt_blocks = await load_db_prompt_blocks(
                        self.name,
                        owner_agent_id=self._db_agent_id,
                        include_disabled=True,
                        include_all_dynamic_overrides=False,
                    )
                if db_prompt_blocks:
                    agent_db_prompt_blocks = db_prompt_blocks
                    agent_prompt_block_overrides = {
                        **prompt_block_overrides,
                        **registered_prompt_block_overrides(db_prompt_blocks),
                    }
                    ctx.set_prompt_block_overrides(agent_prompt_block_overrides)
            agent_prompt_block_overrides = render_prompt_block_templates(
                agent_prompt_block_overrides,
                agent_name=self.name,
                request_context=ctx,
            )
            ctx.set_prompt_block_overrides(agent_prompt_block_overrides)
            session_block_names: list[str] | None = None
            registry_block_names: list[str] | None = None
            if isinstance(prompt_config, dict):
                session_block_names = configured_dynamic_block_names(
                    self.name,
                    prompt_config,
                    role=self.role,
                    prompt_block_overrides=agent_prompt_block_overrides,
                    db_prompt_blocks=agent_db_prompt_blocks,
                    prompt_authority=self._prompt_authority,
                )
                if session_block_names is not None:
                    registry_block_names = [
                        block_id
                        for block_id in session_block_names
                        if prompt_block_registry.get_block(block_id) is not None
                    ]
            if isinstance(snapshot, dict):
                registry_blocks = dict(snapshot)
                for block_name, override in agent_prompt_block_overrides.items():
                    if override.get("type") == "dynamic" and isinstance(override.get("content"), str):
                        registry_blocks[block_name] = override["content"]
                cache_hit = True
            elif snapshot is None:
                # Sentinel: endpoint attempted build_blocks but got empty/timeout.
                # Don't retry — the service is likely still slow.
                registry_blocks = {}
                cache_hit = True
            else:
                if all_snapshots and self.role != ExecutionType.SUB_AGENT:
                    logger.warning(
                        f"Context block snapshot cache miss for root agent '{self.name}' "
                        f"(available keys: {list(all_snapshots.keys())}) — rebuilding blocks on critical path"
                    )
                build_blocks_coro = prompt_block_registry.build_blocks(
                    self.name,
                    names=registry_block_names,
                    metadata_overrides=agent_prompt_block_overrides,
                )
                if self.role == ExecutionType.SUB_AGENT:
                    try:
                        registry_blocks = await asyncio.wait_for(
                            build_blocks_coro,
                            timeout=_SUB_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        logger.warning(
                            f"Prompt block registry timed out for sub-agent '{self.name}' after "
                            f"{_SUB_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS:.1f}s"
                        )
                        context.add_custom_metric("sub_agent_prompt_block_build_timeout", True)
                        registry_blocks = {}
                        all_snapshots[snapshot_key] = None
                        if request_context is not None:
                            request_context.set_context_snapshots(all_snapshots)
                    else:
                        all_snapshots[snapshot_key] = registry_blocks
                        if request_context is not None:
                            request_context.set_context_snapshots(all_snapshots)
                else:
                    try:
                        registry_blocks = await asyncio.wait_for(
                            build_blocks_coro,
                            timeout=_ROOT_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        logger.warning(
                            f"Prompt block registry timed out for root agent '{self.name}' after "
                            f"{_ROOT_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS:.1f}s"
                        )
                        context.add_custom_metric("root_agent_prompt_block_build_timeout", True)
                        context.add_custom_metric("prompt_block_registry_failed", True)
                        registry_blocks = {}
                        all_snapshots[snapshot_key] = None
                    else:
                        all_snapshots[snapshot_key] = registry_blocks
                    if request_context is not None:
                        request_context.set_context_snapshots(all_snapshots)

            if registry_block_names is not None:
                allowed_dynamic_block_names = set(registry_block_names)
                registry_blocks = {
                    name: content for name, content in registry_blocks.items() if name in allowed_dynamic_block_names
                }
            routed_blocks = route_registered_prompt_blocks(
                registry_blocks,
                agent_name=self.name,
                prompt_block_overrides=agent_prompt_block_overrides,
                ordered_block_ids=session_block_names,
            )
            runtime_db_groups = None
            if self.role == ExecutionType.SUB_AGENT:
                runtime_payloads = runtime_db_prompt_blocks(agent_db_prompt_blocks, prompt_config=prompt_config)
                render_runtime_prompt_block_bodies(
                    runtime_payloads,
                    rendered_overrides=agent_prompt_block_overrides,
                    agent_name=self.name,
                    request_context=ctx,
                )
                runtime_db_groups = route_prompt_blocks(
                    runtime_payloads,
                    ordered_block_ids=session_block_names,
                )
            ctx.replace_runtime_prompt_blocks(blocks)
            prepared_runtime_prompt_block_names = add_prompt_block_groups_to_request_context(
                ctx,
                routed_blocks,
                runtime_db_groups,
            )
            blocks = ctx.runtime_prompt_blocks
        except (PromptBlockRowsLoadError, PromptBlockContractError):
            raise
        except (TypeError, RuntimeError, KeyError) as exc:
            logger.warning(f"Prompt block registry failed for agent '{self.name}': {exc}")
            # Surface degradation in execution metrics so dashboards catch
            # silent context loss instead of masking it behind warm-path latency.
            context.add_custom_metric("prompt_block_registry_failed", True)

        ctx.replace_runtime_prompt_blocks(blocks)
        ctx.set_prepared_runtime_prompt_block_names(prepared_runtime_prompt_block_names)

        # Surface which dynamic blocks were injected — useful for debugging
        # "why doesn't the agent know about X?" Persisted via execution metrics.
        ctx.set_context_blocks_injected(list(blocks.keys()))

        total_ms = (time.perf_counter() - prepare_start) * 1000
        logger.debug(
            f"_prepare_request_context({self.name}): {total_ms:.0f}ms total [registry={'hit' if cache_hit else 'miss'}]"
        )
        return ctx

    # Runtime prompt blocks whose content varies within a single conversation
    # (e.g. the user navigates to a different page) and therefore should NOT
    # land in the session-static system prefix — that would invalidate OpenAI's
    # automatic prompt cache and our Anthropic ``cache_control`` breakpoint
    # every time the value changes. Replay-safe keys are injected on the latest
    # user message; request-scoped keys are appended as a temporary trailing system
    # suffix after history cache breakpoints.
    # Tuple (not set) — iteration order is the rendered context order, and
    # a stable order keeps provider prompt-cache behaviour deterministic
    # across turns. Extend by appending; don't reorder without a reason.
    _RUNTIME_USER_CONTEXT_BLOCK_KEYS: tuple[str, ...] = RUNTIME_USER_CONTEXT_BLOCK_KEYS

    def _build_session_context_block(self, request_context: RuntimeContext | None) -> str | None:
        """Build layer-2 (session static) content: user identity, personalization, runtime blocks.

        Runtime blocks whose keys are in ``_RUNTIME_USER_CONTEXT_BLOCK_KEYS``
        are intentionally excluded so the system prefix stays stable across
        turns that would otherwise invalidate provider prompt caches.
        """
        tenant_static_parts, user_session_parts = self._build_session_context_parts(request_context)
        parts = [*tenant_static_parts, *user_session_parts]
        if not parts:
            return None
        return "\n\n".join(parts).strip()

    def _build_session_context_parts(self, request_context: RuntimeContext | None) -> tuple[list[str], list[str]]:
        if request_context is None:
            return [], []

        tenant_static_parts: list[str] = []
        user_session_parts: list[str] = []
        memory_parts: list[str] = []

        context_lines: list[str] = []
        if request_context.user_name:
            context_lines.append(f"Name: {escape(request_context.user_name)}")
        if request_context.user_email:
            context_lines.append(f"Email: {escape(request_context.user_email)}")
        if request_context.user_company:
            context_lines.append(f"Company: {escape(request_context.user_company)}")
        if request_context.user_title:
            context_lines.append(f"Title: {escape(request_context.user_title)}")
        if request_context.user_department:
            context_lines.append(f"Department: {escape(request_context.user_department)}")
        if request_context.user_is_manager:
            context_lines.append("Role: Manager")
        if request_context.user_timezone:
            context_lines.append(f"Timezone: {escape(request_context.user_timezone)}")
        if context_lines:
            user_session_parts.append("<current_user>\n" + "\n".join(context_lines) + "\n</current_user>")

        for key in _TENANT_CACHEABLE_SYSTEM_BLOCK_ORDER:
            block = request_context.runtime_prompt_blocks.get(key)
            if block and block.strip():
                tenant_static_parts.append(block)

        for key, block in request_context.runtime_prompt_blocks.items():
            if key in self._RUNTIME_USER_CONTEXT_BLOCK_KEYS:
                continue
            if key in _TENANT_CACHEABLE_SYSTEM_BLOCK_KEYS:
                continue
            # Preserve RuntimeContext insertion order for arbitrary
            # user-session blocks: configured prompt blocks are inserted in
            # sorted registry order upstream, while caller-supplied order is
            # part of the runtime prompt contract.
            if block.strip():
                if key in _MUTABLE_USER_MEMORY_BLOCK_KEYS:
                    memory_parts.append(block)
                else:
                    user_session_parts.append(block)

        user_session_parts.extend(memory_parts)
        return tenant_static_parts, user_session_parts

    def _build_runtime_system_context_blocks(
        self,
        request_context: RuntimeContext | None,
        *,
        include_datetime: bool = True,
    ) -> list[str]:
        """
        Build composable LLM-only dynamic blocks for active-turn runtime context.

        Returns a list so new context types can be appended here without changing
        the injection contract in _inject_runtime_context_into_messages.

        Per-turn context (page, selection, active goals, memory, wiki) is
        produced upstream by ``_build_request_context`` / ``_render_*`` helpers
        and lives in ``runtime_prompt_blocks[<key>]``. We route it outside the
        session-context block so user navigation and mutable controller state do
        not invalidate the stable system-message prefix used by provider prompt
        caches. Extend by adding the key to ``_RUNTIME_USER_CONTEXT_BLOCK_KEYS``
        and rendering it via the renderer
        registry in request_preparation.

        ``include_datetime=False`` lets callers reuse this exact system-context
        block shape when the datetime slot is resolved separately.
        """
        context_blocks: list[str] = []

        if include_datetime:
            datetime_block = self._build_datetime_context_block_or_none(request_context)
            if datetime_block:
                context_blocks.append(datetime_block)

        context_blocks.extend(self._build_runtime_user_context_blocks(request_context))

        return context_blocks

    def _build_runtime_user_context_blocks(self, request_context: RuntimeContext | None) -> list[str]:
        return self._build_runtime_user_context_blocks_for_keys(request_context, RUNTIME_USER_CONTEXT_BLOCK_KEYS)

    def _build_persisted_runtime_user_context_blocks(self, request_context: RuntimeContext | None) -> list[str]:
        return self._build_runtime_user_context_blocks_for_keys(
            request_context,
            PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS,
        )

    def _build_request_scoped_runtime_context_blocks(self, request_context: RuntimeContext | None) -> list[str]:
        request_scoped_keys = tuple(
            key for key in RUNTIME_USER_CONTEXT_BLOCK_KEYS if key not in PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS
        )
        return self._build_runtime_user_context_blocks_for_keys(
            request_context,
            request_scoped_keys,
        )

    def _build_runtime_user_context_blocks_for_keys(
        self,
        request_context: RuntimeContext | None,
        keys: tuple[str, ...],
    ) -> list[str]:
        context_blocks: list[str] = []
        if request_context is not None:
            for key in keys:
                block = request_context.runtime_prompt_blocks.get(key)
                if not isinstance(block, str):
                    continue
                stripped = block.strip()
                if stripped:
                    context_blocks.append(stripped)

        return context_blocks

    @staticmethod
    def _build_runtime_context_block_or_none(
        block_type: str,
        builder,
        request_context: RuntimeContext | None,
    ) -> str | None:
        try:
            content = builder(request_context)
        except (ValueError, TypeError, RuntimeError) as e:
            logger.debug(f"Failed to build runtime system context block '{block_type}': {e}")
            return None
        if not isinstance(content, str) or not content.strip():
            return None
        return content.strip()

    def _inject_runtime_context_into_messages(
        self,
        *,
        messages: list[dict[str, Any]],
        request_context: RuntimeContext | None,
        invariants: RuntimeContextInvariants | None = None,
    ) -> list[dict[str, Any]]:
        """
        Inject replay-safe context into the latest user message for the active
        turn, and append request-scoped context as a trailing temporary
        system message.

        Runtime context is injected on the LLM-bound message copy; the persisted
        timeline is unchanged. The active user turn is rendered with the same
        compact ``<sent_at/>`` anchor the history rebuilder will emit on the
        next request, so prompt-cache writes from this turn can be read by the
        replayed turn. Page / selection context still applies to the user turn
        because it is persisted and replayed. Mutable context (datetime, active
        goal, wiki, user memory) is a trailing system suffix that is never
        persisted and therefore never sits before a history cache breakpoint.

        ``request_context`` is fixed for the whole ``_do()`` run, so the
        prefixes, reminders, datetime, and dynamic blocks derive from it and
        are invariant for the run: resolved once into ``invariants`` and reused
        every turn so the provider prompt-cache prefix stays stable.

        The injection *target* (latest user message) is still re-derived every
        turn: compaction / reactive recovery can replace ``conversation_history``
        wholesale (so a memoized index could point at a different same-content
        turn), and a sub-agent parent injection can append a later user turn
        mid-loop.
        """
        latest_user_idx: int | None = None
        for index in reversed(range(len(messages))):
            if normalize_role(messages[index].get("role")) == "user":
                latest_user_idx = index
                break
        if latest_user_idx is None:
            return messages

        if invariants is None:
            invariants = self._resolve_runtime_context_invariants(request_context)

        original = messages[latest_user_idx]
        persisted_context_blocks = invariants.persisted_context_blocks
        request_scoped_context_blocks: list[str] = []
        if invariants.should_include_datetime and not self._rebuilder_datetime_prefix_present(original.get("content")):
            datetime_block = invariants.datetime_context_block
            if datetime_block:
                request_scoped_context_blocks.append(datetime_block)
        request_scoped_context_blocks.extend(invariants.request_scoped_context_blocks)

        if (
            not persisted_context_blocks
            and not request_scoped_context_blocks
            and not invariants.reminders
            and not invariants.prefixes
        ):
            return messages

        updated_messages = list(messages)
        updated = dict(original)
        user_content = compose_user_content_with_runtime_context(
            original.get("content"),
            prefixes=invariants.prefixes,
            context_blocks=persisted_context_blocks,
            reminders=invariants.reminders,
        )
        started_at = original.get(USER_TURN_STARTED_AT_KEY)
        if started_at is not None and not self._rebuilder_datetime_prefix_present(user_content):
            user_content = wrap_user_content_with_sent_at_anchor(user_content, started_at)
        updated["content"] = user_content
        updated_messages[latest_user_idx] = updated
        if request_scoped_context_blocks:
            updated_messages.append(
                {
                    "role": MessageRole.SYSTEM,
                    "content": wrap_system_context("\n\n".join(request_scoped_context_blocks)),
                    ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True,
                }
            )
        return updated_messages

    def _resolve_runtime_context_invariants(
        self,
        request_context: RuntimeContext | None,
    ) -> RuntimeContextInvariants:
        """Resolve the run-invariant injection inputs from ``request_context``.

        Everything here is a pure function of ``request_context`` plus a single
        turn-start datetime snapshot. ``_prepare_run`` builds ``request_context``
        once and never mutates it mid-run. The injection target is excluded —
        it is derived by the caller every turn.
        """
        should_include_datetime = self._should_include_datetime(request_context)
        return RuntimeContextInvariants(
            should_include_datetime=should_include_datetime,
            datetime_context_block=(
                self._build_runtime_context_block_or_none(
                    "datetime", self._build_datetime_context_block, request_context
                )
                if should_include_datetime
                else None
            ),
            context_blocks_without_datetime=self._build_runtime_system_context_blocks(
                request_context,
                include_datetime=False,
            ),
            persisted_context_blocks=self._build_persisted_runtime_user_context_blocks(request_context),
            request_scoped_context_blocks=self._build_request_scoped_runtime_context_blocks(request_context),
            reminders=list(request_context.user_prompt_reminder_blocks) if request_context is not None else [],
            prefixes=list(request_context.user_prompt_prefix_blocks) if request_context is not None else [],
        )

    # Prefix the rebuilder always emits when it wraps a prior user turn. We
    # match the ANCHORED form (not just "<datetime>") so a user message that
    # legitimately contains the bare tag — pasted XML, a debug snippet —
    # doesn't trick us into skipping the active-turn datetime context.
    _REBUILDER_DATETIME_PREFIX = "<system_context>\n<datetime>"

    @staticmethod
    def _rebuilder_datetime_prefix_present(content: Any) -> bool:
        """True when a message's content already carries the rebuilder's wrap.

        Supports the multipart (vision) shape by scanning ``text`` parts —
        that's the only place the rebuilder prepends its reminder.
        """
        prefix = PromptMixin._REBUILDER_DATETIME_PREFIX
        if isinstance(content, str):
            return prefix in content
        if isinstance(content, list):
            return any(isinstance(p, dict) and prefix in str(p.get("text", "")) for p in content)
        return False

    def _build_datetime_context_block(self, request_context: RuntimeContext | None) -> str:
        """Datetime block resolved once at the start of an agent run."""
        user_tz = None
        if request_context is not None and request_context.user_timezone:
            user_tz = request_context.user_timezone.strip()
        return format_datetime_block(datetime.now(timezone.utc), user_tz=user_tz)

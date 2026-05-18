# pyright: reportAttributeAccessIssue=false, reportOptionalMemberAccess=false
"""System prompt building, personalization, reminders, and datetime injection."""

from datetime import datetime, timezone
from functools import cached_property
from html import escape
import json
import time
from typing import Any

from framework.agents._models import RuntimeContextInvariants
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType, MessageRole, normalize_role
from framework.models.executable import ExecutionContext
from framework.personalization import (
    DEFAULT_PERSONALIZATION,
    normalize_style,
    normalize_voice,
    style_label_and_description,
    voice_label,
)
from framework.prompts import PromptBuilder, build_prompt
from framework.prompts.configuration import normalize_prompt_block_ids
from framework.prompts.runtime_blocks import (
    RUNTIME_USER_CONTEXT_BLOCK_KEYS,
    compose_user_content_with_runtime_context,
    route_registered_prompt_blocks,
)
from framework.utils.datetime_utils import format_datetime_block

logger = get_logger()

_SNAPSHOT_MISSING = object()


class PromptMixin:
    """Mixin providing system prompt construction and injection for Agent."""

    @cached_property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        if self.config.system_prompt:
            return self.config.system_prompt

        result = build_prompt(
            agent_name=self.name,
            custom_instructions=self.config.custom_instructions,
        )
        return result.prompt

    def _get_runtime_prompt_configuration(self, request_context: dict[str, Any] | None) -> dict[str, Any] | None:
        """Resolve per-request prompt configuration by canonical agent ID key."""
        if not isinstance(request_context, dict):
            return None

        prompt_configs = request_context.get("prompt_configs")
        if not isinstance(prompt_configs, dict):
            return None

        if not isinstance(self._db_agent_id, str) or not self._db_agent_id:
            return None

        config = prompt_configs.get(self._db_agent_id)
        return config if isinstance(config, dict) else None

    def _configured_session_block_names(self, prompt_config: dict[str, Any] | None) -> list[str] | None:
        """Return dynamic block names allowed by a saved prompt config.

        ``prompt_configs.block_ids`` may include configurable dynamic blocks.
        Default configs often contain only static block IDs, so absence of any
        dynamic block IDs means "use dynamic defaults" rather than "disable
        every configurable dynamic block."
        """
        if not isinstance(prompt_config, dict):
            return None

        raw_block_ids = prompt_config.get("block_ids")
        if not isinstance(raw_block_ids, list):
            return None

        from framework.prompts.block_registry import prompt_block_registry

        registrations = prompt_block_registry.list(self.name, block_type="dynamic", renderable_only=True)
        if not any(reg.configurable for reg in registrations):
            return None

        selected = set(normalize_prompt_block_ids(raw_block_ids))
        configurable_names = {reg.name for reg in registrations if reg.configurable}
        if selected.isdisjoint(configurable_names):
            return None

        return [reg.name for reg in registrations if not reg.configurable or reg.name in selected]

    _CONFIGURED_PROMPT_CACHE_TTL_SEC = 600  # 10 minutes

    def _build_configured_system_prompt(self, prompt_config: dict[str, Any]) -> str | None:
        """Build a runtime prompt from stored prompt configuration."""
        block_ids = prompt_config.get("block_ids")
        if not isinstance(block_ids, list) or not block_ids:
            return None

        # Cache keyed on the canonical JSON encoding of prompt_config. The
        # encoding is stable (sort_keys) so structurally equal configs map to
        # the same key; strings are natively hashable so no separate digest
        # is needed. prompt_config is stable within a conversation, but a
        # dynamic @prompt_block builder's output can evolve without the
        # config changing, so entries carry a TTL and stale renders get
        # rebuilt.
        cache_key = json.dumps(prompt_config, sort_keys=True)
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
            builder = PromptBuilder(self.name)
            builder.set_enabled_blocks(block_ids)

            custom_instructions = prompt_config.get("custom_instructions")
            if isinstance(custom_instructions, str):
                builder.set_custom_instructions(custom_instructions)
            elif isinstance(self.config.custom_instructions, str):
                builder.set_custom_instructions(self.config.custom_instructions)

            result = builder.build()
            if len(self._configured_prompt_cache) >= 100:
                self._configured_prompt_cache.popitem(last=False)  # Evict LRU
            self._configured_prompt_cache[cache_key] = (result.prompt, now)
            return result.prompt
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(f"Failed to build configured system prompt for '{self.name}': {e}")
            return None

    def _build_system_messages(self, *, request_context: dict[str, Any] | None) -> list[dict[str, Any]]:
        """Build a single system message combining agent prompt and session context.

        Uses one system message for cross-provider compatibility (Anthropic only
        supports a single system parameter). Internal structure separates
        agent-static content from session-static content so provider-level cache
        breakpoints can be added later without changing the message contract.

        Layer 1 (agent static): base prompt blocks, custom instructions
        Layer 2 (session static): user identity, personalization, runtime blocks
        Layer 3 (turn ephemeral): datetime -- injected on the user message, not here
        """
        prompt_config = self._get_runtime_prompt_configuration(request_context)
        configured_prompt = self._build_configured_system_prompt(prompt_config) if prompt_config else None
        base_prompt = (request_context or {}).get("system_prompt_override") or configured_prompt or self.system_prompt

        parts: list[str] = [base_prompt]

        session_context = self._build_session_context_block(request_context)
        if session_context:
            parts.append(session_context)

        agent_response_preferences = self._build_agent_response_preferences_block(request_context)
        if agent_response_preferences:
            parts.append(agent_response_preferences)

        if self.role == ExecutionType.SUB_AGENT and self.config.max_turns:
            parts.append(
                f"You have a limit of {self.config.max_turns} tool-calling turns per invocation. Plan accordingly."
            )
        if self.role == ExecutionType.SUB_AGENT:
            parts.append(
                "If the parent agent sends you a message while you are working in the background, treat it as live "
                "parent feedback. Answer briefly when helpful, incorporate any new instruction, then continue the "
                "original delegated task unless the parent explicitly changes, cancels, or completes it."
            )

        return [{"role": MessageRole.SYSTEM, "content": "\n\n".join(parts)}]

    def _build_agent_response_preferences_block(self, request_context: dict[str, Any] | None) -> str | None:
        """Render per-agent response defaults.

        User personalization from the settings page is a MainAgent-only prompt
        block. Sub-agents instead use their own AgentConfig defaults, optionally
        overridden for one delegated call through private request context.
        """
        if self.role != ExecutionType.SUB_AGENT:
            return None

        overrides = None
        if isinstance(request_context, dict) and isinstance(request_context.get("_agent_response_preferences"), dict):
            overrides = request_context["_agent_response_preferences"]

        voice = normalize_voice((overrides or {}).get("voice", self.config.voice))
        style = normalize_style((overrides or {}).get("style", self.config.style))
        has_voice = voice != DEFAULT_PERSONALIZATION["voice"]
        style_details = style_label_and_description(style)
        if not has_voice and style_details is None:
            return None

        lines = [
            "<response_preferences>",
            "Follow these response defaults naturally and silently. Do not mention them explicitly.",
        ]
        if has_voice:
            lines.append(f"Voice: {voice_label(voice)}")
        if style_details is not None:
            label, description = style_details
            lines.append(f"Style: {label} - {description}")
        lines.append("</response_preferences>")
        return "\n".join(lines)

    def _should_include_datetime(self, request_context: dict[str, Any] | None) -> bool:
        """
        Determine whether to inject the runtime datetime block.

        Precedence:
        1) Explicit per-request override via request_context["include_datetime"] (if provided)
        2) Default True
        """
        if isinstance(request_context, dict):
            override = request_context.get("include_datetime")
            if isinstance(override, bool):
                return override

        if isinstance(self._include_datetime, bool):
            return self._include_datetime

        self._include_datetime = True
        return True

    async def _prepare_request_context(
        self, request_context: dict[str, Any] | None, context: ExecutionContext
    ) -> dict[str, Any]:
        """Prepare per-request prompt context before LLM execution.

        Builds all dynamic prompt blocks for this agent from the unified
        prompt block registry. Blocks are cached per-agent per-execution and
        reused within the same tool-call loop so sub-agents get their own
        snapshot.
        """
        prepare_start = time.perf_counter()
        ctx = dict(request_context) if isinstance(request_context, dict) else {}
        if isinstance(ctx.get("_context_snapshots"), dict):
            ctx["_context_snapshots"] = dict(ctx["_context_snapshots"])

        raw_blocks = ctx.get("runtime_prompt_blocks")
        blocks = (
            {
                key: value.strip()
                for key, value in raw_blocks.items()
                if isinstance(key, str) and isinstance(value, str) and value.strip()
            }
            if isinstance(raw_blocks, dict)
            else {}
        )

        cache_hit = False
        prompt_config = self._get_runtime_prompt_configuration(ctx)
        session_block_names = self._configured_session_block_names(prompt_config)
        session_block_name_set = set(session_block_names) if session_block_names is not None else None
        raw_prompt_block_overrides = ctx.get("_prompt_block_overrides")
        prompt_block_overrides = raw_prompt_block_overrides if isinstance(raw_prompt_block_overrides, dict) else {}
        try:
            from framework.prompts.block_registry import prompt_block_registry

            all_snapshots = ctx.get("_context_snapshots")
            if not isinstance(all_snapshots, dict):
                all_snapshots = {}
                ctx["_context_snapshots"] = all_snapshots

            snapshot_key = self._db_agent_id if isinstance(self._db_agent_id, str) and self._db_agent_id else self.name
            snapshot = all_snapshots.get(snapshot_key, _SNAPSHOT_MISSING)
            if snapshot is _SNAPSHOT_MISSING and snapshot_key != self.name:
                snapshot = all_snapshots.get(self.name, _SNAPSHOT_MISSING)
            if isinstance(snapshot, dict):
                registry_blocks = dict(snapshot)
                if session_block_name_set is not None:
                    registry_blocks = {
                        key: value for key, value in registry_blocks.items() if key in session_block_name_set
                    }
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
                registry_blocks = await prompt_block_registry.build_blocks(
                    self.name,
                    block_type="dynamic",
                    names=session_block_names,
                    metadata_overrides=prompt_block_overrides,
                )
                all_snapshots[snapshot_key] = registry_blocks

            routed_blocks = route_registered_prompt_blocks(
                registry_blocks,
                agent_name=self.name,
                prompt_block_overrides=prompt_block_overrides,
            )
            for value in routed_blocks.sorted_user_prefixes():
                target = ctx.setdefault("_user_prompt_prefix_blocks", [])
                if isinstance(target, list):
                    target.append(value)
            for value in routed_blocks.sorted_user_reminders():
                target = ctx.setdefault("_user_prompt_reminder_blocks", [])
                if isinstance(target, list):
                    target.append(value)
            for _, block_name, content in sorted(routed_blocks.system_blocks):
                if block_name not in blocks:
                    blocks[block_name] = content
        except (ValueError, TypeError, RuntimeError, KeyError) as exc:
            logger.warning(f"Prompt block registry failed for agent '{self.name}': {exc}")
            # Surface degradation in execution metrics so dashboards catch
            # silent context loss instead of masking it behind warm-path latency.
            context.add_custom_metric("prompt_block_registry_failed", True)

        ctx["runtime_prompt_blocks"] = blocks

        # Surface which context blocks were injected — useful for debugging
        # "why doesn't the agent know about X?" Persisted via execution metrics.
        ctx["_context_blocks_injected"] = list(blocks.keys())

        total_ms = (time.perf_counter() - prepare_start) * 1000
        logger.debug(
            f"_prepare_request_context({self.name}): {total_ms:.0f}ms total [registry={'hit' if cache_hit else 'miss'}]"
        )
        return ctx

    # Runtime prompt blocks whose content varies within a single conversation
    # (e.g. the user navigates to a different page) and therefore should NOT
    # land in the system message — that would invalidate OpenAI's automatic
    # prompt cache and our Anthropic ``cache_control`` breakpoint every time
    # the value changes. These keys are routed through
    # ``_build_runtime_system_context_blocks`` so the content is injected as
    # per-turn context on the latest user message instead, leaving the
    # system prefix stable across navigation.
    # Tuple (not set) — iteration order is the rendered context order, and
    # a stable order keeps provider prompt-cache behaviour deterministic
    # across turns. Extend by appending; don't reorder without a reason.
    _RUNTIME_USER_CONTEXT_BLOCK_KEYS: tuple[str, ...] = RUNTIME_USER_CONTEXT_BLOCK_KEYS

    def _build_session_context_block(self, request_context: dict[str, Any] | None) -> str | None:
        """Build layer-2 (session static) content: user identity, personalization, runtime blocks.

        Runtime blocks whose keys are in ``_RUNTIME_USER_CONTEXT_BLOCK_KEYS``
        are intentionally excluded so the system prefix stays stable across
        turns that would otherwise invalidate provider prompt caches.
        """
        if not isinstance(request_context, dict):
            return None

        parts: list[str] = []

        context_lines: list[str] = []
        if request_context.get("user_name"):
            context_lines.append(f"Name: {escape(str(request_context['user_name']))}")
        if request_context.get("user_email"):
            context_lines.append(f"Email: {escape(str(request_context['user_email']))}")
        if request_context.get("user_company"):
            context_lines.append(f"Company: {escape(str(request_context['user_company']))}")
        if request_context.get("user_title"):
            context_lines.append(f"Title: {escape(str(request_context['user_title']))}")
        if request_context.get("user_department"):
            context_lines.append(f"Department: {escape(str(request_context['user_department']))}")
        if request_context.get("user_is_manager"):
            context_lines.append("Role: Manager")
        if request_context.get("user_timezone"):
            context_lines.append(f"Timezone: {escape(str(request_context['user_timezone']))}")
        if context_lines:
            parts.append("<current_user>\n" + "\n".join(context_lines) + "\n</current_user>")

        runtime_prompt_blocks = request_context.get("runtime_prompt_blocks")
        if isinstance(runtime_prompt_blocks, dict):
            for key, block in runtime_prompt_blocks.items():
                if key in self._RUNTIME_USER_CONTEXT_BLOCK_KEYS:
                    continue
                if isinstance(block, str) and block.strip():
                    parts.append(block)

        if not parts:
            return None
        return "\n\n".join(parts).strip()

    @staticmethod
    def _extract_user_prompt_blocks(request_context: dict[str, Any] | None, key: str) -> list[str]:
        if not isinstance(request_context, dict):
            return []
        raw = request_context.get(key)
        if not isinstance(raw, list):
            return []
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]

    def _build_runtime_system_context_blocks(
        self,
        request_context: dict[str, Any] | None,
        *,
        include_datetime: bool = True,
    ) -> list[str]:
        """
        Build composable LLM-only context blocks injected into the active user turn.

        Returns a list so new context types can be appended here without changing
        the injection contract in _inject_runtime_context_into_messages.

        Per-turn ephemeral context (page, selection) is produced upstream by
        ``_build_request_context`` / ``_render_*`` helpers and lives in
        ``runtime_prompt_blocks[<key>]``. We route it to the current-turn
        ``<system_context>`` layer rather than the session-context block so
        user navigation does not invalidate the stable system-message prefix
        used by provider prompt caches. Extend by adding the key to
        ``_RUNTIME_USER_CONTEXT_BLOCK_KEYS`` and rendering it via the renderer
        registry in request_preparation.

        ``include_datetime=False`` lets the caller skip the datetime slot when
        the latest user message already carries one from history rebuild.
        """
        context_blocks: list[str] = []

        if include_datetime and self._should_include_datetime(request_context):
            datetime_block = self._try_build_runtime_context_block(
                "datetime", self._build_datetime_context_block, request_context
            )
            if datetime_block:
                context_blocks.append(datetime_block)

        for key in self._RUNTIME_USER_CONTEXT_BLOCK_KEYS:
            context_block = self._extract_runtime_block(request_context, key)
            if context_block:
                context_blocks.append(context_block)

        return context_blocks

    @staticmethod
    def _extract_runtime_block(request_context: dict[str, Any] | None, key: str) -> str | None:
        if not isinstance(request_context, dict):
            return None
        runtime_prompt_blocks = request_context.get("runtime_prompt_blocks")
        if not isinstance(runtime_prompt_blocks, dict):
            return None
        block = runtime_prompt_blocks.get(key)
        if not isinstance(block, str):
            return None
        stripped = block.strip()
        return stripped or None

    @staticmethod
    def _try_build_runtime_context_block(
        block_type: str,
        builder,
        request_context: dict[str, Any] | None,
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
        request_context: dict[str, Any] | None,
        invariants: RuntimeContextInvariants | None = None,
    ) -> list[dict[str, Any]]:
        """
        Inject runtime context into the latest user message for the active turn.

        Runtime context is injected on the LLM-bound message copy; the persisted
        timeline is unchanged. The history rebuilder also wraps prior user
        turns with a ``<datetime>`` block derived from ``started_at`` — if
        the latest user message already carries one (rebuilder prepended it
        before the active turn ran) the datetime slot is dropped here to
        avoid a double-wrap. Page / selection context still applies.

        ``request_context`` is fixed for the whole ``_do()`` run, so the
        prefixes, reminders, and non-datetime context blocks derive from it
        and are invariant for the run: resolved once into ``invariants`` and
        reused every turn so the provider prompt-cache prefix stays stable.

        The injection *target* (latest user message) and the datetime block
        are re-derived every turn — both are cheap and genuinely per-turn:
        the latest-user reverse scan is O(history), and compaction / reactive
        recovery can replace ``conversation_history`` wholesale (so a memoized
        index could point at a different same-content turn), while a sub-agent
        parent injection can append a later user turn mid-loop. The datetime
        block must reflect the current ``now``. Output is byte-identical to
        resolving everything from scratch each turn; only *when* the
        run-invariant work happens changed. Without ``invariants`` (direct
        ``chat`` calls outside a run) every turn resolves from scratch.
        """
        latest_user_idx: int | None = None
        for index in range(len(messages) - 1, -1, -1):
            if normalize_role(messages[index].get("role")) == "user":
                latest_user_idx = index
                break
        if latest_user_idx is None:
            return messages

        if invariants is None:
            invariants = self._resolve_runtime_context_invariants(request_context)

        already_has_datetime = self._content_has_datetime(messages[latest_user_idx].get("content"))
        include_datetime = not already_has_datetime and invariants.should_include_datetime

        context_blocks: list[str] = []
        if include_datetime:
            datetime_block = self._try_build_runtime_context_block(
                "datetime", self._build_datetime_context_block, request_context
            )
            if datetime_block:
                context_blocks.append(datetime_block)
        context_blocks.extend(invariants.context_blocks_without_datetime)

        if not context_blocks and not invariants.reminders and not invariants.prefixes:
            return messages

        updated_messages = list(messages)
        original = updated_messages[latest_user_idx]
        updated = dict(original)
        updated["content"] = compose_user_content_with_runtime_context(
            original.get("content"),
            prefixes=invariants.prefixes,
            context_blocks=context_blocks,
            reminders=invariants.reminders,
        )
        updated_messages[latest_user_idx] = updated
        return updated_messages

    def _resolve_runtime_context_invariants(
        self,
        request_context: dict[str, Any] | None,
    ) -> RuntimeContextInvariants:
        """Resolve the run-invariant injection inputs from ``request_context``.

        Everything here is a pure function of ``request_context``, which
        ``_prepare_run`` builds once and never mutates mid-run. The datetime
        block and the injection target are excluded — they are the only
        per-turn-varying inputs and are derived by the caller every turn.
        """
        return RuntimeContextInvariants(
            should_include_datetime=self._should_include_datetime(request_context),
            context_blocks_without_datetime=self._build_runtime_system_context_blocks(
                request_context,
                include_datetime=False,
            ),
            reminders=self._extract_user_prompt_blocks(request_context, "_user_prompt_reminder_blocks"),
            prefixes=self._extract_user_prompt_blocks(request_context, "_user_prompt_prefix_blocks"),
        )

    # Prefix the rebuilder always emits when it wraps a prior user turn. We
    # match the ANCHORED form (not just "<datetime>") so a user message that
    # legitimately contains the bare tag — pasted XML, a debug snippet —
    # doesn't trick us into skipping the active-turn datetime context.
    _REBUILDER_DATETIME_PREFIX = "<system_context>\n<datetime>"

    @staticmethod
    def _content_has_datetime(content: Any) -> bool:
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

    def _build_datetime_context_block(self, request_context: dict[str, Any] | None) -> str:
        """Per-request datetime block so "now" is always current."""
        user_tz = None
        if isinstance(request_context, dict):
            tz = request_context.get("user_timezone")
            if isinstance(tz, str) and tz.strip():
                user_tz = tz.strip()
        return format_datetime_block(datetime.now(timezone.utc), user_tz=user_tz)

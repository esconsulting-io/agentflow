"""System prompt building, personalization, reminders, and datetime injection."""

import asyncio
import hashlib
import json
from datetime import datetime, timezone
from functools import cached_property
from typing import Any
from zoneinfo import ZoneInfo

from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType, MessageRole
from framework.models.executable import ExecutionContext
from framework.prompts import PromptBuilder, build_prompt

logger = get_logger()


class PromptMixin:
    """Mixin providing system prompt construction and injection for Agent."""

    @cached_property
    def system_prompt(self) -> str:
        """Get the agent system prompt."""
        if self.config.system_prompt:
            return self.config.system_prompt

        result = build_prompt(
            agent_name=self.name,
            context=self.config.additional_context,
            custom_instructions=self.config.custom_instructions,
            # Datetime is injected per-request in `_build_system_messages` so it stays fresh.
            include_datetime=False,
        )
        return result.prompt

    def _get_runtime_prompt_configuration(self, request_context: dict[str, Any] | None) -> dict[str, Any] | None:
        """Resolve per-request prompt configuration by canonical agent ID key."""
        if not isinstance(request_context, dict):
            return None

        prompt_configurations = request_context.get("prompt_configurations")
        if not isinstance(prompt_configurations, dict):
            return None

        if not isinstance(self._db_agent_id, str) or not self._db_agent_id:
            return None

        config = prompt_configurations.get(self._db_agent_id)
        return config if isinstance(config, dict) else None

    def _build_configured_system_prompt(self, prompt_config: dict[str, Any]) -> str | None:
        """Build a runtime prompt from stored prompt configuration."""
        selected_blocks = prompt_config.get("selected_blocks")
        if not isinstance(selected_blocks, list) or not selected_blocks:
            return None

        # Cache keyed on config hash — prompt_config is stable within a conversation.
        cache_key = hashlib.md5(json.dumps(prompt_config, sort_keys=True).encode()).hexdigest()
        cached = self._configured_prompt_cache.get(cache_key)
        if cached is not None:
            return cached

        try:
            builder = PromptBuilder(self.name)
            selected_block_ids = {b for b in selected_blocks if isinstance(b, str)}
            for block_id in builder.blocks:
                builder.blocks[block_id].enabled = block_id in selected_block_ids

            # Datetime is injected per-request in _build_system_messages.
            builder.set_datetime(False)

            block_overrides = prompt_config.get("block_overrides")
            if isinstance(block_overrides, dict):
                builder.set_block_overrides(block_overrides)

            custom_blocks = prompt_config.get("custom_blocks")
            if isinstance(custom_blocks, list):
                builder.set_custom_blocks(custom_blocks)

            block_order = prompt_config.get("block_order")
            if isinstance(block_order, list):
                builder.set_block_order([b for b in block_order if isinstance(b, str)])

            custom_instructions = prompt_config.get("custom_instructions")
            if isinstance(custom_instructions, str):
                builder.set_custom_instructions(custom_instructions)
            elif isinstance(self.config.custom_instructions, str):
                builder.set_custom_instructions(self.config.custom_instructions)

            result = builder.build(additional_context=self.config.additional_context)
            # Evict oldest entries if cache exceeds 10 entries.
            if len(self._configured_prompt_cache) >= 10:
                oldest_key = next(iter(self._configured_prompt_cache))
                del self._configured_prompt_cache[oldest_key]
            self._configured_prompt_cache[cache_key] = result.prompt
            return result.prompt
        except Exception as e:
            logger.warning(f"Failed to build configured system prompt for '{self.name}': {e}")
            return None

    def _build_system_messages(self, *, request_context: dict[str, Any] | None) -> list[dict[str, Any]]:
        """
        Build the system message(s) to prepend for an LLM call.

        We intentionally keep the base agent system prompt as its own system message
        so LiteLLM prompt caching can remain effective even when we add per-user or
        per-request context in a second system message.
        """
        prompt_config = self._get_runtime_prompt_configuration(request_context)
        configured_prompt = self._build_configured_system_prompt(prompt_config) if prompt_config else None
        base_prompt = (
            (request_context or {}).get("system_prompt_override")
            or configured_prompt
            or self.system_prompt
        )
        messages: list[dict[str, Any]] = [{"role": MessageRole.SYSTEM, "content": base_prompt}]

        extra_blocks: list[str] = []
        request_context_block = self._build_request_context_block(request_context)
        if request_context_block:
            extra_blocks.append(request_context_block)

        if self.role == ExecutionType.SUB_AGENT and self.config.max_turns:
            extra_blocks.append(
                f"You have a limit of {self.config.max_turns} tool-calling turns per invocation. Plan accordingly."
            )

        if extra_blocks:
            messages.append({"role": MessageRole.SYSTEM, "content": "\n\n".join(extra_blocks)})

        return messages

    def _should_include_datetime(self, request_context: dict[str, Any] | None) -> bool:
        """
        Determine whether to inject the runtime datetime block.

        Precedence:
        1) Explicit per-request override via request_context["include_datetime"] (if provided)
        2) Agent prompt configuration store (include_datetime flag)
        3) Default True
        """
        if isinstance(request_context, dict):
            override = request_context.get("include_datetime")
            if isinstance(override, bool):
                return override

        prompt_config = self._get_runtime_prompt_configuration(request_context)
        if isinstance(prompt_config, dict):
            config_include_datetime = prompt_config.get("include_datetime")
            if isinstance(config_include_datetime, bool):
                return config_include_datetime

        if isinstance(self._include_datetime, bool):
            return self._include_datetime

        self._include_datetime = True
        return True

    def _build_personalization_block(self, request_context: dict[str, Any] | None) -> str | None:
        if not isinstance(request_context, dict):
            return None

        personalization = request_context.get("personalization")
        if not isinstance(personalization, dict):
            return None

        base_style = personalization.get("baseStyleTone")
        about_user = personalization.get("aboutUser")
        custom_instructions = personalization.get("customInstructions")

        base_style = base_style.strip().lower() if isinstance(base_style, str) else "default"
        about_user = about_user.strip() if isinstance(about_user, str) else ""
        custom_instructions = custom_instructions.strip() if isinstance(custom_instructions, str) else ""

        if base_style == "default" and not about_user and not custom_instructions:
            return None

        lines: list[str] = [
            "<user_editable_context>",
            "The user provided the following information about themselves. This profile is shown in all conversations, but is usually not relevant.",
            "Before answering, silently decide if the request is directly related / related / tangentially related / not related to the profile. Only reference the profile when directly related.",
        ]

        if about_user:
            lines.extend(["", "About user:", f"```{about_user}```"])

        if custom_instructions:
            lines.extend(
                [
                    "",
                    "Response preferences:",
                    "Follow the instructions below naturally, without repeating, referencing, echoing, or mirroring any of their wording.",
                    "These instructions must guide your behavior silently and must not be mentioned explicitly.",
                    f"```{custom_instructions}```",
                ]
            )

        if base_style != "default":
            lines.extend(["", f"Base style and tone: {base_style}"])

        lines.append("</user_editable_context>")
        return "\n".join(lines).strip()

    async def _prepare_request_context(
        self, request_context: dict[str, Any] | None, _context: ExecutionContext
    ) -> dict[str, Any]:
        """Prepare per-request prompt context before LLM execution.

        Runs the context engine first (registered @context_block builders for
        this agent), then fills any remaining gaps from the agent's own
        runtime_prompt_block_builders dict.

        Context engine blocks are built once per conversation and reused on
        subsequent turns (per-conversation snapshot). The snapshot is stored
        on request_context["_context_snapshot"] so it persists across turns
        within the same conversation.
        """
        ctx = dict(request_context) if isinstance(request_context, dict) else {}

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

        # Phase 1: Context engine blocks (per-conversation snapshot).
        # If a snapshot already exists on the context, reuse it.
        # Otherwise build fresh and store it for subsequent turns.
        try:
            from framework.context.engine import global_context_registry

            snapshot = ctx.get("_context_snapshot")
            if isinstance(snapshot, dict):
                engine_blocks = snapshot
            else:
                engine_blocks = await global_context_registry.build_blocks(self.name)
                ctx["_context_snapshot"] = engine_blocks

            for key, value in engine_blocks.items():
                if key not in blocks:
                    blocks[key] = value
        except Exception as exc:
            logger.warning("Context engine failed for agent '%s': %s", self.name, exc)

        # Phase 2: Run agent-specific runtime_prompt_block_builders for any
        # keys still missing (e.g. available_skills).
        block_builders = (
            self.runtime_prompt_block_builders if isinstance(self.runtime_prompt_block_builders, dict) else {}
        )
        missing_keys = [key for key in block_builders if key not in blocks]
        if missing_keys:
            results = await asyncio.gather(
                *(block_builders[key]() for key in missing_keys),
                return_exceptions=True,
            )
            for key, result in zip(missing_keys, results, strict=False):
                if isinstance(result, Exception):
                    logger.warning(
                        "Runtime prompt block '%s' failed for agent '%s': %s",
                        key, self.name, result,
                    )
                    continue
                if isinstance(result, str) and result.strip():
                    blocks[key] = result.strip()

        ctx["runtime_prompt_blocks"] = blocks
        return ctx

    def _build_request_context_block(self, request_context: dict[str, Any] | None) -> str | None:
        if not isinstance(request_context, dict):
            return None

        parts: list[str] = []

        context_lines: list[str] = []
        if request_context.get("user_name"):
            context_lines.append(f"Name: {request_context['user_name']}")
        if request_context.get("user_email"):
            context_lines.append(f"Email: {request_context['user_email']}")
        if request_context.get("user_company"):
            context_lines.append(f"Company: {request_context['user_company']}")
        if request_context.get("user_title"):
            context_lines.append(f"Title: {request_context['user_title']}")
        if request_context.get("user_department"):
            context_lines.append(f"Department: {request_context['user_department']}")
        if request_context.get("user_is_manager"):
            context_lines.append("Role: Manager")
        if request_context.get("user_timezone"):
            context_lines.append(f"Timezone: {request_context['user_timezone']}")
        if context_lines:
            parts.append("<current_user>\n" + "\n".join(context_lines) + "\n</current_user>")

        runtime_prompt_blocks = request_context.get("runtime_prompt_blocks")
        if isinstance(runtime_prompt_blocks, dict):
            for block in runtime_prompt_blocks.values():
                if isinstance(block, str) and block.strip():
                    parts.append(block.strip())

        if not parts:
            return None
        return "\n\n".join(parts).strip()

    @staticmethod
    def _is_user_message_role(role: Any) -> bool:
        if role in (MessageRole.USER, "user"):
            return True
        return getattr(role, "value", None) == "user"

    @staticmethod
    def _append_reminder_to_user_content(
        content: Any,
        reminder_block: str,
    ) -> Any:
        """Append reminder text to user content while preserving content shape."""
        if isinstance(content, str):
            base = content.rstrip()
            return f"{base}\n\n{reminder_block}" if base else reminder_block
        if isinstance(content, list):
            updated = list(content)
            updated.append({"type": "text", "text": reminder_block})
            return updated
        if content is None:
            return reminder_block
        return f"{str(content).rstrip()}\n\n{reminder_block}"

    def _build_runtime_system_reminders(self, request_context: dict[str, Any] | None) -> list[str]:
        """
        Build composable LLM-only reminder blocks injected into the active user turn.

        Returns a list so new reminder types can be appended here without changing
        the injection contract in _inject_system_reminders_into_messages.
        """
        reminders: list[str] = []

        if self._should_include_datetime(request_context):
            reminder = self._try_build_reminder("datetime", self._build_datetime_context_block, request_context)
            if reminder:
                reminders.append(reminder)

        return reminders

    @staticmethod
    def _try_build_reminder(reminder_type: str, builder, request_context: dict[str, Any] | None) -> str | None:
        try:
            content = builder(request_context)
        except Exception as e:
            logger.debug("Failed to build system reminder '%s': %s", reminder_type, e)
            return None
        if not isinstance(content, str) or not content.strip():
            return None
        return f'<system_reminder type="{reminder_type}">\n{content.strip()}\n</system_reminder>'

    def _inject_system_reminders_into_messages(
        self,
        *,
        messages: list[dict[str, Any]],
        request_context: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """
        Inject runtime reminders into the latest user message for the active turn.

        This modifies only the outbound LLM message copy (not persisted conversation
        history), so reminders remain invisible in the user-facing timeline.
        """
        reminders = self._build_runtime_system_reminders(request_context)
        if not reminders:
            return messages

        latest_user_idx: int | None = None
        for index in range(len(messages) - 1, -1, -1):
            if self._is_user_message_role(messages[index].get("role")):
                latest_user_idx = index
                break
        if latest_user_idx is None:
            return messages

        reminder_block = "<system_reminders>\n" + "\n\n".join(reminders) + "\n</system_reminders>"

        updated_messages = list(messages)
        original = updated_messages[latest_user_idx]
        updated = dict(original)
        updated["content"] = self._append_reminder_to_user_content(
            original.get("content"),
            reminder_block,
        )
        updated_messages[latest_user_idx] = updated
        return updated_messages

    def _build_datetime_context_block(self, request_context: dict[str, Any] | None) -> str:
        """
        Per-request datetime block so "now" is always current.

        Includes UTC time always and, when available, the user's timezone-local time.
        """
        now_utc = datetime.now(timezone.utc).replace(microsecond=0)
        user_tz = None
        if isinstance(request_context, dict):
            tz = request_context.get("user_timezone")
            if isinstance(tz, str) and tz.strip():
                user_tz = tz.strip()

        lines: list[str] = ["<datetime>"]
        lines.append(f"  utc_iso: {now_utc.isoformat()}")
        lines.append(f"  utc_date: {now_utc.strftime('%Y-%m-%d')}")
        lines.append(f"  utc_time: {now_utc.strftime('%H:%M:%S')}")
        lines.append(f"  utc_day_of_week: {now_utc.strftime('%A')}")

        if user_tz:
            try:
                now_local = now_utc.astimezone(ZoneInfo(user_tz))
                lines.append(f"  user_timezone: {user_tz}")
                lines.append(f"  user_iso: {now_local.isoformat()}")
                lines.append(f"  user_date: {now_local.strftime('%Y-%m-%d')}")
                lines.append(f"  user_time: {now_local.strftime('%H:%M:%S')}")
                lines.append(f"  user_day_of_week: {now_local.strftime('%A')}")
            except Exception as e:
                # If timezone parsing fails, omit local fields (UTC is still present).
                logger.debug(f"Skipping invalid user timezone '{user_tz}': {e}")

        lines.append("</datetime>")
        return "\n".join(lines).strip()

"""Runtime helpers for inline and database-backed prompt blocks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from framework.prompts.block_registry import PromptBlockRegistry, prompt_block_registry, wrap_prompt_block
from framework.prompts.configuration import normalize_prompt_block_ids
from framework.prompts.metadata_overrides import (
    effective_prompt_block_override,
    prompt_block_enabled,
    prompt_block_order,
    prompt_block_targets_agent,
)
from framework.prompts.system_context import wrap_system_context, wrap_system_reminders

# Runtime prompt blocks whose content varies within a conversation and therefore
# belongs on the active user turn rather than in the cached system prefix.
RUNTIME_USER_CONTEXT_BLOCK_KEYS: tuple[str, ...] = ("page", "selection")


@dataclass(slots=True)
class RuntimePromptBlockGroups:
    """Prompt blocks grouped by final model-message placement."""

    system_blocks: list[tuple[int, str, str]] = field(default_factory=list)
    user_prefix_blocks: list[tuple[int, str, str]] = field(default_factory=list)
    user_reminder_blocks: list[tuple[int, str, str]] = field(default_factory=list)

    def sorted_system(self) -> list[str]:
        return [content for _, _, content in sorted(self.system_blocks)]

    def sorted_user_prefixes(self) -> list[str]:
        return [content for _, _, content in sorted(self.user_prefix_blocks)]

    def sorted_user_reminders(self) -> list[str]:
        return [content for _, _, content in sorted(self.user_reminder_blocks)]


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _order_value(value: Any) -> int:
    if isinstance(value, bool):
        return 10_000
    return value if isinstance(value, int) else 10_000


def _clean_blocks(blocks: list[str] | None) -> list[str]:
    if not isinstance(blocks, list):
        return []
    return [block.strip() for block in blocks if isinstance(block, str) and block.strip()]


def _is_enabled(block: dict[str, Any]) -> bool:
    return block.get("enabled", True) is not False


def route_prompt_blocks(blocks: list[dict[str, Any]] | None) -> RuntimePromptBlockGroups:
    """Validate, wrap, and route prompt blocks into system/user buckets."""
    groups = RuntimePromptBlockGroups()
    for block in blocks or []:
        if not isinstance(block, dict) or not _is_enabled(block):
            continue
        name = block.get("name")
        body = block.get("body")
        if not isinstance(name, str) or not isinstance(body, str):
            continue
        wrapped = wrap_prompt_block(name, body)
        if not wrapped:
            continue

        scope = block.get("scope") if isinstance(block.get("scope"), str) else "turn"
        if scope not in {"conversation", "turn"}:
            scope = "turn"
        message = block.get("message") if isinstance(block.get("message"), str) else None
        if message not in {"system", "user"}:
            message = "user" if scope == "turn" else "system"
        tags = _string_list(block.get("tags"))
        entry = (_order_value(block.get("order")), name, wrapped)
        if message == "system":
            groups.system_blocks.append(entry)
        elif "reminder" in tags:
            groups.user_reminder_blocks.append(entry)
        else:
            groups.user_prefix_blocks.append(entry)
    return groups


def route_registered_prompt_blocks(
    blocks: Mapping[str, str] | None,
    *,
    agent_name: str,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> RuntimePromptBlockGroups:
    """Route already-rendered local prompt blocks using registry metadata."""
    groups = RuntimePromptBlockGroups()
    if not blocks:
        return groups
    overrides = prompt_block_overrides or {}
    for name, content in blocks.items():
        if not isinstance(content, str) or not content.strip():
            continue
        reg = registry.get_block(name)
        override = effective_prompt_block_override(agent_name, overrides.get(name))
        if override and override.get("enabled") is False:
            continue

        message = override.get("message") if override else None
        scope = override.get("scope") if override else None
        tags = override.get("tags") if override else None
        if reg is not None:
            resolved_message = message if message in {"system", "user"} else reg.message
            resolved_scope = scope if scope in {"conversation", "turn"} else reg.scope
            resolved_tags = _string_list(tags) if isinstance(tags, list) else reg.tags
            order = override.get("order") if override and "order" in override else reg.order
        else:
            resolved_message = "system"
            resolved_scope = "conversation"
            resolved_tags = _string_list(tags) if isinstance(tags, list) else []
            order = override.get("order") if override else None

        entry = (_order_value(order), name, content.strip())
        if resolved_message == "user" or resolved_scope == "turn":
            if "reminder" in resolved_tags:
                groups.user_reminder_blocks.append(entry)
            else:
                groups.user_prefix_blocks.append(entry)
        else:
            groups.system_blocks.append(entry)
    return groups


def get_default_dynamic_block_ids(
    agent_name: str,
    *,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> list[str]:
    """Return configurable dynamic block defaults for ``agent_name``."""
    overrides = prompt_block_overrides or {}
    registrations = []
    for reg in registry.list(None if overrides else agent_name, block_type="dynamic", renderable_only=True):
        override = effective_prompt_block_override(agent_name, overrides.get(reg.name))
        if (
            reg.configurable
            and prompt_block_enabled(reg, override)
            and prompt_block_targets_agent(reg, agent_name, override)
        ):
            registrations.append(reg)
    registrations.sort(
        key=lambda reg: (
            prompt_block_order(reg, effective_prompt_block_override(agent_name, overrides.get(reg.name))),
            reg.name,
        )
    )
    return [reg.name for reg in registrations]


def configured_dynamic_block_names(
    agent_name: str,
    prompt_config: Mapping[str, Any] | None,
    *,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> list[str] | None:
    """Return dynamic block names selected by prompt config.

    ``None`` means there is no saved config, so runtime should use registry
    defaults. A list, including ``[]``, is authoritative.
    """
    if not isinstance(prompt_config, Mapping):
        return None

    raw_dynamic_ids = prompt_config.get("dynamic_block_ids")
    if not isinstance(raw_dynamic_ids, list):
        return None
    selected = set(normalize_prompt_block_ids(raw_dynamic_ids))
    overrides = prompt_block_overrides or {}
    registrations = []
    for reg in registry.list(None if overrides else agent_name, block_type="dynamic", renderable_only=True):
        override = effective_prompt_block_override(agent_name, overrides.get(reg.name))
        if prompt_block_enabled(reg, override) and prompt_block_targets_agent(reg, agent_name, override):
            registrations.append(reg)
    registrations.sort(
        key=lambda reg: (
            prompt_block_order(reg, effective_prompt_block_override(agent_name, overrides.get(reg.name))),
            reg.name,
        )
    )
    return [reg.name for reg in registrations if not reg.configurable or reg.name in selected]


def route_configured_registered_prompt_blocks(
    blocks: Mapping[str, str] | None,
    *,
    agent_name: str,
    prompt_config: Mapping[str, Any] | None = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> RuntimePromptBlockGroups:
    """Filter and route rendered dynamic blocks using prompt config semantics."""
    selected_names = configured_dynamic_block_names(
        agent_name,
        prompt_config,
        prompt_block_overrides=prompt_block_overrides,
        registry=registry,
    )
    filtered_blocks = blocks
    if selected_names is not None and blocks:
        allowed = set(selected_names)
        filtered_blocks = {name: content for name, content in blocks.items() if name in allowed}
    return route_registered_prompt_blocks(
        filtered_blocks,
        agent_name=agent_name,
        prompt_block_overrides=prompt_block_overrides,
        registry=registry,
    )


def add_registered_prompt_block_groups_to_request_context(
    request_context: dict[str, Any],
    groups: RuntimePromptBlockGroups,
) -> None:
    """Add routed registered dynamic blocks to request context."""
    add_user_blocks_to_request_context(
        request_context,
        prefixes=groups.sorted_user_prefixes(),
        reminders=groups.sorted_user_reminders(),
    )
    system_blocks = request_context.setdefault("runtime_prompt_blocks", {})
    if not isinstance(system_blocks, dict):
        system_blocks = {}
        request_context["runtime_prompt_blocks"] = system_blocks
    for _, block_name, content in sorted(groups.system_blocks):
        if block_name not in system_blocks:
            system_blocks[block_name] = content


def add_system_blocks_to_request_context(request_context: dict[str, Any], blocks: list[str]) -> None:
    if not blocks:
        return
    runtime_blocks = request_context.setdefault("runtime_prompt_blocks", {})
    if not isinstance(runtime_blocks, dict):
        runtime_blocks = {}
        request_context["runtime_prompt_blocks"] = runtime_blocks
    index = 0
    for block in blocks:
        while f"prompt_block:{index}" in runtime_blocks:
            index += 1
        runtime_blocks[f"prompt_block:{index}"] = block
        index += 1


def add_user_blocks_to_request_context(
    request_context: dict[str, Any],
    *,
    prefixes: list[str],
    reminders: list[str],
) -> None:
    if prefixes:
        existing = request_context.setdefault("_user_prompt_prefix_blocks", [])
        if isinstance(existing, list):
            existing.extend(prefixes)
    if reminders:
        existing = request_context.setdefault("_user_prompt_reminder_blocks", [])
        if isinstance(existing, list):
            existing.extend(reminders)


def extract_runtime_user_context_blocks(request_context: dict[str, Any] | None) -> list[str]:
    """Return page/selection-style runtime blocks in model injection order."""
    if not isinstance(request_context, dict):
        return []
    runtime_blocks = request_context.get("runtime_prompt_blocks")
    if not isinstance(runtime_blocks, dict):
        return []
    blocks: list[str] = []
    for key in RUNTIME_USER_CONTEXT_BLOCK_KEYS:
        block = runtime_blocks.get(key)
        if isinstance(block, str) and block.strip():
            blocks.append(block.strip())
    return blocks


def prepend_to_user_content(content: Any, prefix_block: str) -> Any:
    """Prepend prompt-block context while preserving message content shape."""
    if isinstance(content, str):
        base = content.lstrip()
        return f"{prefix_block}\n\n{base}" if base else prefix_block
    if isinstance(content, list):
        return [{"type": "text", "text": prefix_block}, *list(content)]
    if content is None:
        return prefix_block
    return f"{prefix_block}\n\n{str(content).lstrip()}"


def append_to_user_content(content: Any, context_block: str) -> Any:
    """Append generated context while preserving message content shape."""
    if isinstance(content, str):
        base = content.rstrip()
        return f"{base}\n\n{context_block}" if base else context_block
    if isinstance(content, list):
        updated = list(content)
        updated.append({"type": "text", "text": context_block})
        return updated
    if content is None:
        return context_block
    return f"{str(content).rstrip()}\n\n{context_block}"


def compose_user_content_with_runtime_context(
    content: Any,
    *,
    prefixes: list[str] | None = None,
    context_blocks: list[str] | None = None,
    reminders: list[str] | None = None,
) -> Any:
    """Compose user-visible text with hidden current-turn runtime context."""
    prefix_block = "\n\n".join(_clean_blocks(prefixes)).strip()
    system_context_parts = _clean_blocks(context_blocks)
    system_reminder_parts = _clean_blocks(reminders)
    updated = content
    if prefix_block:
        updated = prepend_to_user_content(updated, prefix_block)
    if system_context_parts:
        updated = append_to_user_content(updated, wrap_system_context("\n\n".join(system_context_parts)))
    if system_reminder_parts:
        updated = append_to_user_content(updated, wrap_system_reminders("\n\n".join(system_reminder_parts)))
    return updated


def build_user_turn_input_with_runtime_context(
    content: Any,
    *,
    prefixes: list[str] | None = None,
    context_blocks: list[str] | None = None,
    reminders: list[str] | None = None,
) -> Any:
    """Compose the hidden replay input for a user turn.

    This mirrors active LLM injection, excluding datetime. Datetime is rebuilt
    from the persisted part timestamp by HistoryRebuilder, so storing it here
    would double-inject historical turns.
    """
    return compose_user_content_with_runtime_context(
        content,
        prefixes=prefixes,
        context_blocks=context_blocks,
        reminders=reminders,
    )


__all__ = [
    "RUNTIME_USER_CONTEXT_BLOCK_KEYS",
    "RuntimePromptBlockGroups",
    "add_system_blocks_to_request_context",
    "add_registered_prompt_block_groups_to_request_context",
    "add_user_blocks_to_request_context",
    "append_to_user_content",
    "build_user_turn_input_with_runtime_context",
    "compose_user_content_with_runtime_context",
    "configured_dynamic_block_names",
    "extract_runtime_user_context_blocks",
    "get_default_dynamic_block_ids",
    "prepend_to_user_content",
    "route_configured_registered_prompt_blocks",
    "route_registered_prompt_blocks",
    "route_prompt_blocks",
]

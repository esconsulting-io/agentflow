"""Runtime helpers for inline and database-backed prompt blocks."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from framework.execution.runtime_context import RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import (
    PromptBlockRegistry,
    default_prompt_block_message,
    prompt_block_registry,
    resolve_prompt_block_placement,
    validate_prompt_block_placement,
    validate_prompt_tags,
    wrap_prompt_block,
)
from framework.prompts.catalog import build_prompt_block_catalog, resolve_effective_prompt_block_ids
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.metadata_overrides import (
    effective_prompt_block_override,
    prompt_block_order,
    prompt_block_registrations_with_overrides,
    validate_prompt_block_overrides,
)
from framework.prompts.system_context import wrap_system_reminders, wrap_turn_context

logger = get_logger()

# Runtime prompt blocks whose content varies within a conversation and therefore
# belongs on the active user turn rather than in the cached system prefix.
# Every key here is persisted into the durable turn input, so the live turn and
# its later replay render the same bytes; a runtime block that could not be
# persisted has no home here, because the next rebuild of that turn would drop
# it. Every other runtime rider has been relocated to a cache-stable home. The
# wiki listing renders in the cached system prefix (it is catalog state, not
# per-turn context) and active goal state is deliberately absent: it used to
# ride here as an ``active_goal`` block, which meant every goal-mode request
# rebuilt a full goal snapshot into a trailing request-scoped system message
# -- and the provider hoists that message into the cached prefix, so the prefix
# changed whenever the goal did and no message-level cache read ever landed.
# Goal state now reaches the model as persisted ``<goal_transition>``
# conversation events written where the transition happens
# (framework/goals/transition_events.py).
PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS: tuple[str, ...] = ("page", "selection")

# When a saved composition supplies the ordering, configured blocks sort by
# their composition index (0..n). Blocks outside the composition — inline
# request blocks, memory reminders — keep their registry-domain order but are
# offset past every configured index so the two ordering domains never
# interleave: configured blocks first in configured order, then unconfigured
# blocks in registry order.
UNCONFIGURED_PROMPT_BLOCK_ORDER_OFFSET = 1_000_000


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

    def add_reminders(
        self,
        blocks: list[str],
        *,
        name_prefix: str,
        order: int = UNCONFIGURED_PROMPT_BLOCK_ORDER_OFFSET + 10_000,
    ) -> None:
        self.user_reminder_blocks.extend((order, f"{name_prefix}:{index}", block) for index, block in enumerate(blocks))


def merge_prompt_block_groups(
    *groups: RuntimePromptBlockGroups | None,
) -> RuntimePromptBlockGroups:
    """Merge prompt block groups so ordering is honored across sources."""
    merged = RuntimePromptBlockGroups()
    for group in groups:
        if group is None:
            continue
        merged.system_blocks.extend(group.system_blocks)
        merged.user_prefix_blocks.extend(group.user_prefix_blocks)
        merged.user_reminder_blocks.extend(group.user_reminder_blocks)
    return merged


def _validate_runtime_block_tags(value: Any) -> list[str]:
    return validate_prompt_tags(value)


def _validate_runtime_block_order(value: Any) -> int:
    if value is None:
        return 10_000
    if isinstance(value, bool) or not isinstance(value, int):
        raise PromptBlockContractError("prompt block order must be an integer")
    return value


def _resolve_prompt_block_order(name: str, raw_order: Any, configured_order: Mapping[str, int]) -> int:
    if name in configured_order:
        return configured_order[name]
    resolved = _validate_runtime_block_order(raw_order)
    if configured_order:
        resolved += UNCONFIGURED_PROMPT_BLOCK_ORDER_OFFSET
    return resolved


def _validate_runtime_block_scope(value: Any) -> str:
    if value is None:
        return "turn"
    if value not in {"conversation", "turn"}:
        raise PromptBlockContractError("prompt block scope must be 'conversation' or 'turn'")
    return value


def _validate_runtime_block_message(value: Any, *, scope: str) -> str:
    if value is None:
        return default_prompt_block_message(scope)
    validate_prompt_block_placement(scope=scope, message=value)
    return value


def _validate_block_list(blocks: list[str] | None, field_name: str) -> list[str]:
    if blocks is None:
        return []
    if not isinstance(blocks, list):
        raise PromptBlockContractError(f"{field_name} must be a list")
    validated: list[str] = []
    for index, block in enumerate(blocks):
        if not isinstance(block, str):
            raise PromptBlockContractError(f"{field_name}[{index}] must be a string")
        if not block:
            raise PromptBlockContractError(f"{field_name}[{index}] cannot be empty")
        if block != block.strip():
            raise PromptBlockContractError(f"{field_name}[{index}] cannot include surrounding whitespace")
        validated.append(block)
    return validated


def _is_enabled(block: dict[str, Any]) -> bool:
    enabled = block.get("enabled", True)
    if not isinstance(enabled, bool):
        raise PromptBlockContractError("prompt block enabled must be a boolean")
    return enabled


def route_prompt_blocks(
    blocks: list[dict[str, Any]] | None,
    *,
    ordered_block_ids: list[str] | None = None,
) -> RuntimePromptBlockGroups:
    """Validate, wrap, and route prompt blocks into system/user buckets."""
    groups = RuntimePromptBlockGroups()
    if blocks is None:
        return groups
    if not isinstance(blocks, list):
        raise PromptBlockContractError("prompt blocks must be a list")
    configured_order = {name: index for index, name in enumerate(ordered_block_ids or [])}
    for index, block in enumerate(blocks):
        if not isinstance(block, dict):
            raise PromptBlockContractError(f"prompt block at index {index} must be an object")
        if not _is_enabled(block):
            continue
        name = block.get("name")
        body = block.get("body")
        if not isinstance(name, str):
            raise PromptBlockContractError(f"prompt block at index {index} name must be a string")
        if not isinstance(body, str):
            raise PromptBlockContractError(f"prompt block {name!r} body must be a string")
        wrapped = wrap_prompt_block(name, body)
        if not wrapped:
            raise PromptBlockContractError(f"prompt block {name!r} body cannot be blank")

        scope = _validate_runtime_block_scope(block.get("scope"))
        message = _validate_runtime_block_message(block.get("message"), scope=scope)
        tags = _validate_runtime_block_tags(block.get("tags"))
        resolved_order = _resolve_prompt_block_order(name, block.get("order"), configured_order)
        entry = (resolved_order, name, wrapped)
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
    ordered_block_ids: list[str] | None = None,
) -> RuntimePromptBlockGroups:
    """Route already-rendered local prompt blocks using registry metadata."""
    groups = RuntimePromptBlockGroups()
    if not blocks:
        return groups
    overrides = validate_prompt_block_overrides(prompt_block_overrides)
    configured_order = {name: index for index, name in enumerate(ordered_block_ids or [])}
    for name, content in blocks.items():
        if not isinstance(content, str):
            raise PromptBlockContractError(f"registered prompt block {name!r} content must be a string")
        if not content:
            raise PromptBlockContractError(f"registered prompt block {name!r} content cannot be empty")
        if content != content.strip():
            raise PromptBlockContractError(
                f"registered prompt block {name!r} content cannot include surrounding whitespace"
            )
        reg = registry.get_block(name)
        override = effective_prompt_block_override(agent_name, overrides.get(name))
        if override and "enabled" in override:
            enabled = override["enabled"]
            if not isinstance(enabled, bool):
                raise PromptBlockContractError("prompt block override enabled must be a boolean")
            if not enabled:
                continue

        tags = override.get("tags") if override else None
        if reg is not None:
            placement = resolve_prompt_block_placement(
                block_name=name,
                updates=override,
                default_message=reg.message,
                default_mode=reg.mode,
                default_scope=reg.scope,
            )
            resolved_tags = _validate_runtime_block_tags(tags) if tags is not None else reg.tags
            order = override.get("order") if override and "order" in override else reg.order
        else:
            placement = resolve_prompt_block_placement(
                block_name=name,
                updates=override,
                default_message="system",
                default_scope="conversation",
            )
            resolved_tags = _validate_runtime_block_tags(tags)
            order = override.get("order") if override else None

        resolved_order = _resolve_prompt_block_order(name, order, configured_order)
        entry = (resolved_order, name, content)
        if placement.message == "user":
            if "reminder" in resolved_tags:
                groups.user_reminder_blocks.append(entry)
            else:
                groups.user_prefix_blocks.append(entry)
        else:
            groups.system_blocks.append(entry)
    return groups


def get_configurable_dynamic_block_ids(
    agent_name: str,
    *,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> list[str]:
    """Return every configurable dynamic block currently valid for ``agent_name``."""
    overrides = validate_prompt_block_overrides(prompt_block_overrides)
    registrations = [
        (reg, override)
        for reg, override in prompt_block_registrations_with_overrides(
            agent_name=agent_name,
            registrations=registry.list(
                None if overrides else agent_name,
                block_type="dynamic",
                renderable_only=True,
            ),
            overrides=overrides,
        )
        if reg.configurable
    ]
    registrations.sort(key=lambda item: (prompt_block_order(item[0], item[1]), item[0].name))
    return [reg.name for reg, _override in registrations]


def get_default_dynamic_block_ids(
    agent_name: str,
    *,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> list[str]:
    """Return the default configurable dynamic block selection for ``agent_name``."""
    return get_configurable_dynamic_block_ids(
        agent_name,
        prompt_block_overrides=prompt_block_overrides,
        registry=registry,
    )


def resolve_configured_prompt_composition(
    agent_name: str,
    prompt_config: Mapping[str, Any] | None,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    db_prompt_blocks: list[Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> tuple[list[str] | None, list[str] | None]:
    """Resolve ``(effective_block_ids, dynamic_block_names)`` from saved config.

    ``(None, None)`` means no saved composition applies — the config is unset —
    so runtime uses registry defaults.
    """
    if not isinstance(prompt_config, Mapping) or "block_ids" not in prompt_config:
        return None, None
    overrides = validate_prompt_block_overrides(prompt_block_overrides)
    catalog = build_prompt_block_catalog(
        agent_name=agent_name,
        role=role,
        prompt_block_overrides=overrides,
        db_prompt_blocks=db_prompt_blocks,
        registry=registry,
    )
    effective_block_ids = resolve_effective_prompt_block_ids(catalog, prompt_config["block_ids"])
    catalog_by_id = {item.id: item for item in catalog}
    dynamic_block_names = [
        block_id for block_id in effective_block_ids if catalog_by_id[block_id].block_type == "dynamic"
    ]
    return effective_block_ids, dynamic_block_names


def configured_dynamic_block_names(
    agent_name: str,
    prompt_config: Mapping[str, Any] | None,
    *,
    role: Any = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    db_prompt_blocks: list[Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> list[str] | None:
    """Return dynamic block names selected by prompt config.

    ``None`` means there is no saved config, so runtime should use registry
    defaults. A list, including ``[]``, is authoritative.
    """
    _effective_block_ids, dynamic_block_names = resolve_configured_prompt_composition(
        agent_name,
        prompt_config,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
        db_prompt_blocks=db_prompt_blocks,
        registry=registry,
    )
    return dynamic_block_names


def route_configured_registered_prompt_blocks(
    blocks: Mapping[str, str] | None,
    *,
    agent_name: str,
    role: Any = None,
    prompt_config: Mapping[str, Any] | None = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    db_prompt_blocks: list[Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry = prompt_block_registry,
) -> RuntimePromptBlockGroups:
    """Filter and route rendered dynamic blocks using prompt config semantics."""
    effective_block_ids, selected_names = resolve_configured_prompt_composition(
        agent_name,
        prompt_config,
        role=role,
        prompt_block_overrides=prompt_block_overrides,
        db_prompt_blocks=db_prompt_blocks,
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
        ordered_block_ids=effective_block_ids,
    )


def _unique_runtime_prompt_block_name(request_context: RuntimeContext, block_name: str) -> str:
    if block_name not in request_context.runtime_prompt_blocks:
        return block_name
    index = 0
    while f"prompt_block:{index}" in request_context.runtime_prompt_blocks:
        index += 1
    return f"prompt_block:{index}"


def add_prompt_block_groups_to_request_context(
    request_context: RuntimeContext,
    *groups: RuntimePromptBlockGroups,
) -> list[str]:
    """Add DB/runtime and registered prompt groups in one sorted pass."""
    merged = merge_prompt_block_groups(*groups)
    added_names: list[str] = []
    request_context.add_user_prompt_blocks(
        prefixes=merged.sorted_user_prefixes(),
        reminders=merged.sorted_user_reminders(),
    )
    added_names.extend(block_name for _, block_name, _content in sorted(merged.user_prefix_blocks))
    added_names.extend(block_name for _, block_name, _content in sorted(merged.user_reminder_blocks))
    for _, block_name, content in sorted(merged.system_blocks):
        inserted_name = _unique_runtime_prompt_block_name(request_context, block_name)
        request_context.add_runtime_prompt_block(
            inserted_name,
            content,
        )
        added_names.append(inserted_name)
    return added_names


def extract_persisted_runtime_user_context_blocks(request_context: RuntimeContext | None) -> list[str]:
    """Return the runtime user-context blocks, in model injection order."""
    if request_context is None:
        return []
    blocks: list[str] = []
    for key in PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS:
        if key not in request_context.runtime_prompt_blocks:
            continue
        block = request_context.runtime_prompt_blocks[key]
        if not isinstance(block, str):
            raise PromptBlockContractError(f"runtime prompt block {key!r} content must be a string")
        if not block:
            raise PromptBlockContractError(f"runtime prompt block {key!r} content cannot be empty")
        if block != block.strip():
            raise PromptBlockContractError(
                f"runtime prompt block {key!r} content cannot include surrounding whitespace"
            )
        blocks.append(block)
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
    prefix_parts = _validate_block_list(prefixes, "prefixes")
    prefix_block = "\n\n".join(prefix_parts)
    turn_context_parts = _validate_block_list(context_blocks, "context_blocks")
    system_reminder_parts = _validate_block_list(reminders, "reminders")
    updated = content
    if prefix_block:
        updated = prepend_to_user_content(updated, prefix_block)
    if turn_context_parts:
        updated = append_to_user_content(updated, wrap_turn_context("\n\n".join(turn_context_parts)))
    if system_reminder_parts:
        updated = append_to_user_content(updated, wrap_system_reminders("\n\n".join(system_reminder_parts)))
    return updated


def build_user_turn_input_with_runtime_context(
    content: Any,
    *,
    prefixes: list[str] | None = None,
    context_blocks: list[str] | None = None,
) -> Any:
    """Compose the hidden replay input for a user turn.

    This mirrors active LLM injection except for two things, and the difference
    is deliberate in both cases.

    The ``<sent_at/>`` anchor is not stored: ``stamp_user_message`` renders it
    from the part's own ``started_at`` on every rebuild, so storing it here
    would double-stamp every historical turn.

    Reminders are not stored either -- they are current-turn notices, regenerated
    from current state by their producer, and a stale copy replayed forever
    would be worse than none. That exclusion is a real constraint on producers
    rather than a gap: anything rendered into the reminder lane is absent from
    this replay input, so the live request and its own rebuild render different
    bytes and the prompt-cache prefix breaks on the next request. Content that
    must survive the rebuild belongs in a durable conversation event, which is
    where the goal-mode guidance and the periodic goal re-anchor both went.
    """
    return compose_user_content_with_runtime_context(
        content,
        prefixes=prefixes,
        context_blocks=context_blocks,
    )


__all__ = [
    "PERSISTED_RUNTIME_USER_CONTEXT_BLOCK_KEYS",
    "RuntimePromptBlockGroups",
    "add_prompt_block_groups_to_request_context",
    "append_to_user_content",
    "build_user_turn_input_with_runtime_context",
    "compose_user_content_with_runtime_context",
    "configured_dynamic_block_names",
    "extract_persisted_runtime_user_context_blocks",
    "get_configurable_dynamic_block_ids",
    "get_default_dynamic_block_ids",
    "merge_prompt_block_groups",
    "prepend_to_user_content",
    "route_configured_registered_prompt_blocks",
    "route_registered_prompt_blocks",
    "route_prompt_blocks",
]

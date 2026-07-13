"""Shared prompt assembly logic for @agent and @sub_agent decorators."""

from typing import Any


def build_system_prompt_from_decorator(
    *,
    agent_name: str,
    execution_role: str | None = None,
    system_prompt: str | None,
    role: str | None,
    blocks: list[str] | None,
    block_overrides: dict[str, dict[str, Any]] | None,
) -> str | None:
    """Resolve the system prompt for an agent decorator.

    Priority: system_prompt > role/blocks assembly > None (runtime fallback).
    When role is provided without an explicit block list, the agent's default
    prompt blocks are used and the role block is inserted only if absent.
    """
    if system_prompt is not None:
        return system_prompt

    if role is None and blocks is None:
        return None

    from framework.prompts import build_prompt
    from framework.prompts.agent_blocks import get_agent_blocks
    from framework.prompts.configuration import validate_prompt_block_ids

    resolved_blocks = validate_prompt_block_ids(
        list(blocks) if blocks is not None else list(get_agent_blocks(agent_name, role=execution_role)),
        field_name="blocks",
    )
    if role is not None:
        if blocks is None:
            if "role" not in resolved_blocks:
                resolved_blocks.insert(0, "role")
        elif "role" not in resolved_blocks:
            raise ValueError("role= requires the 'role' block to be included in blocks=")

    overrides = dict(block_overrides) if block_overrides is not None else {}
    if role is not None:
        overrides["role"] = {"content": role}

    return build_prompt(
        blocks=resolved_blocks,
        agent_name=agent_name,
        role=execution_role,
        block_overrides=overrides or None,
    ).prompt


def build_agent_config_kwargs(
    *,
    agent_name: str,
    agent_description: str,
    resolved_system_prompt: str | None,
    icon: str | None,
    icon_type: str | None,
    label: str | None,
    enable_reflection: bool,
    custom_instructions: str | None,
    additional_context_for_prompt: dict[str, Any] | None,
    llm_config: dict[str, Any] | None,
    max_reflection_attempts: int | None,
    voice: str | None,
    style: str | None,
    verbosity: str | None,
    agent_id: str | None,
) -> dict[str, Any]:
    """Assemble ``AgentConfig`` kwargs from decorator inputs.

    Shared by ``@agent`` and ``@sub_agent``: both decorators forward the same
    set of optional LLM/personalization knobs, and ``AgentConfig`` distinguishes
    "caller omitted" from "caller set None" by key presence — so optional
    values are only inserted when the caller supplied them.
    """
    kwargs: dict[str, Any] = {
        "name": agent_name,
        "description": agent_description,
        "system_prompt": resolved_system_prompt,
        "icon": icon,
        "icon_type": icon_type or "heroicon",
        "enable_reflection": enable_reflection,
        "custom_instructions": custom_instructions,
        "additional_context": additional_context_for_prompt,
    }
    optional_values: dict[str, Any] = {
        "llm_config": llm_config,
        "max_reflection_attempts": max_reflection_attempts,
        "voice": voice,
        "style": style,
        "verbosity": verbosity,
        "id": agent_id,
        "label": label,
    }
    for name, value in optional_values.items():
        if value is not None:
            kwargs[name] = value
    return kwargs

"""Shared prompt assembly logic for @agent and @sub_agent decorators."""

from typing import Any


def build_system_prompt_from_decorator(
    *,
    agent_name: str,
    system_prompt: str | None,
    role: str | None,
    blocks: list[str] | None,
    block_overrides: dict[str, dict[str, Any]] | None,
) -> str | None:
    """Resolve the system prompt for an agent decorator.

    Priority: system_prompt > role/blocks assembly > None (runtime fallback).
    """
    if system_prompt is not None:
        return system_prompt

    if role is None and blocks is None:
        return None

    from framework.prompts import build_prompt
    from framework.prompts.agent_blocks import get_agent_blocks

    resolved_blocks = blocks if blocks is not None else get_agent_blocks(agent_name)
    if role is not None and "role" not in resolved_blocks:
        raise ValueError("role= requires the 'role' block to be included in blocks=")

    overrides = dict(block_overrides or {})
    if role is not None:
        overrides["role"] = {"content": role}

    return build_prompt(
        blocks=resolved_blocks,
        agent_name=agent_name,
        block_overrides=overrides or None,
    ).prompt

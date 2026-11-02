"""Shared AgentConfig assembly for the @agent and @sub_agent decorators."""

from typing import Any


def build_agent_config_kwargs(
    *,
    agent_name: str,
    agent_description: str,
    icon: str | None,
    icon_type: str | None,
    label: str | None,
    enable_reflection: bool,
    reflection_model: str | None,
    image_generation_model: str | None,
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
        "icon": icon,
        "icon_type": icon_type or "heroicon",
        "enable_reflection": enable_reflection,
        "additional_context": additional_context_for_prompt,
    }
    optional_values: dict[str, Any] = {
        "llm_config": llm_config,
        "max_reflection_attempts": max_reflection_attempts,
        "reflection_model": reflection_model,
        "image_generation_model": image_generation_model,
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

"""Agent configuration values keyed by settings path, shared by the settings tools."""

from __future__ import annotations

from pydantic import JsonValue

from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.prompt_chips import effective_prompt_chips, prompt_chip_source


def agent_base_values(agent: AgentConfig) -> dict[str, JsonValue]:
    return {
        "profile.description": agent.description,
        "profile.icon": agent.icon,
        "profile.iconColor": agent.icon_color,
        "response.voice": agent.voice,
        "response.style": agent.style,
        "response.verbosity": agent.verbosity,
        "model.llmConfig": agent.llm_config,
        "model.memoryPolicy": agent.memory_policy.model_dump(mode="json", by_alias=True),
        "model.maxTurns": agent.max_turns,
        "model.keepMessages": agent.keep_messages,
        "context.additionalContext": agent.additional_context,
        "prompts.promptChips": [chip.model_dump(mode="json") for chip in effective_prompt_chips(agent.prompt_chips)],
        "prompts.promptChipsSource": prompt_chip_source(agent.prompt_chips),
    }

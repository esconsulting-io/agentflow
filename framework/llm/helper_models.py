"""AgentFlow-owned helper model assignments."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final


class AgentFlowLLMHelper(StrEnum):
    AUTOCOMPLETE = "autocomplete"
    CONVERSATION_TITLE = "conversation_title"
    FOLLOW_UP_SUGGESTIONS = "follow_up_suggestions"
    WELCOME_INTRO = "welcome_intro"


@dataclass(frozen=True)
class HelperModelConfig:
    default_model: str
    requires_json_schema: bool = False


DEFAULT_AGENTFLOW_HELPER_MODEL = "openai/gpt-5.4-mini"

AGENTFLOW_LLM_HELPERS: Final[dict[AgentFlowLLMHelper, HelperModelConfig]] = {
    AgentFlowLLMHelper.AUTOCOMPLETE: HelperModelConfig(DEFAULT_AGENTFLOW_HELPER_MODEL),
    AgentFlowLLMHelper.CONVERSATION_TITLE: HelperModelConfig(DEFAULT_AGENTFLOW_HELPER_MODEL),
    AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS: HelperModelConfig(
        DEFAULT_AGENTFLOW_HELPER_MODEL,
        requires_json_schema=True,
    ),
    AgentFlowLLMHelper.WELCOME_INTRO: HelperModelConfig(DEFAULT_AGENTFLOW_HELPER_MODEL),
}


def default_agentflow_helper_models() -> dict[str, str]:
    return {helper.value: config.default_model for helper, config in AGENTFLOW_LLM_HELPERS.items()}

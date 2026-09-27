"""AgentFlow-owned helper model assignments."""

from __future__ import annotations

from enum import StrEnum


class AgentFlowLLMHelper(StrEnum):
    AUTOCOMPLETE = "autocomplete"
    CONVERSATION_TITLE = "conversation_title"
    CONVERSATION_TOPICS = "conversation_topics"
    FOLLOW_UP_SUGGESTIONS = "follow_up_suggestions"
    WELCOME_INTRO = "welcome_intro"

    @property
    def requires_structured_output(self) -> bool:
        return self in {AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS, AgentFlowLLMHelper.CONVERSATION_TOPICS}


def default_agentflow_helper_models() -> dict[str, str]:
    return {helper.value: "openai/gpt-5.4-mini" for helper in AgentFlowLLMHelper}

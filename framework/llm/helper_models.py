"""AgentFlow-owned helpers and their tenant model assignments.

A tenant assignment maps a helper to an explicit model id, or to ``null`` to turn the helper off. A helper with no
entry runs on the model waterfall: the tenant Default model, then the cheapest enabled capable model.
"""

from __future__ import annotations

from enum import StrEnum


class AgentFlowLLMHelper(StrEnum):
    AUTOCOMPLETE = "autocomplete"
    CONVERSATION_TITLE = "conversation_title"
    CONVERSATION_TOPICS = "conversation_topics"
    FOLLOW_UP_SUGGESTIONS = "follow_up_suggestions"
    WELCOME_INTRO = "welcome_intro"

    @property
    def requires_json_schema(self) -> bool:
        return self == AgentFlowLLMHelper.CONVERSATION_TOPICS

    @property
    def requires_json_object(self) -> bool:
        return self == AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS

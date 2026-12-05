"""Select Settings authoring instructions from the conversation's recorded origin."""

from framework.database.base import ConversationData
from framework.models.inline_prompt_block import InlinePromptBlock

_SETTINGS_MODES = {
    "skills_settings": ("skills_settings_authoring", "skill-authoring"),
    "tools_settings": ("tools_settings_authoring", "tool-authoring"),
    "artifacts_settings": ("artifacts_settings_renderer_authoring", "artifact-authoring"),
    "agents_settings": ("agents_settings_authoring", "resource-authoring"),
    "guardrails_settings": ("guardrails_settings_authoring", "resource-authoring"),
    "knowledge_bases_settings": ("knowledge_bases_settings_authoring", "resource-authoring"),
}


def settings_authoring_block(conversation: ConversationData) -> InlinePromptBlock | None:
    if conversation.origin_type not in {"embedded_chat", "user_chat"} or not conversation.origin_metadata:
        return None
    surface = conversation.origin_metadata.get("surface")
    mode = _SETTINGS_MODES.get(surface) if isinstance(surface, str) else None
    if mode is None:
        return None
    name, skill = mode
    drafting = surface in {"agents_settings", "guardrails_settings", "knowledge_bases_settings"}
    return InlinePromptBlock(
        name=name,
        message="system",
        mode="cached",
        scope="conversation",
        body=(
            "Design a reviewable draft using the assigned resource-authoring skill. Read the creation schema and emit "
            "the matching draft_agent, draft_guardrail or draft_knowledge_base artifact; do not register the resource "
            "until the user selects Create in its review panel. Return the draft's exact artifact reference."
            if drafting
            else f"Load the assigned {skill} skill. For requests to create or apply changes, use the resource tools "
            "and their approval flow. Produce an editable preview only when requested; "
            "a preview does not register a resource."
        ),
    )

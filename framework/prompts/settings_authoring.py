"""Select Settings authoring instructions from the conversation's recorded origin."""

from framework.database.base import ConversationData
from framework.models.inline_prompt_block import InlinePromptBlock

_SETTINGS_MODES = {
    "skills_settings": ("skills_settings_authoring", "skill-authoring"),
    "tools_settings": ("tools_settings_authoring", "tool-authoring"),
    "artifacts_settings": ("artifacts_settings_renderer_authoring", "artifact-authoring"),
}


def settings_authoring_block(conversation: ConversationData) -> InlinePromptBlock | None:
    if conversation.origin_type not in {"embedded_chat", "user_chat"} or not conversation.origin_metadata:
        return None
    surface = conversation.origin_metadata.get("surface")
    mode = _SETTINGS_MODES.get(surface) if isinstance(surface, str) else None
    if mode is None:
        return None
    name, skill = mode
    return InlinePromptBlock(
        name=name,
        message="system",
        mode="cached",
        scope="conversation",
        body=f"Load the assigned {skill} skill. For requests to create or apply changes, use the resource tools "
        "and their approval flow. Produce an editable preview only when requested; "
        "a preview does not register a resource.",
    )

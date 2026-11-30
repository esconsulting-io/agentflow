"""Select Settings authoring instructions from the conversation's recorded origin."""

from framework.database.base import ConversationData
from framework.models.inline_prompt_block import InlinePromptBlock

_SETTINGS_MODES = {
    "skills_settings": ("skills_settings_authoring", "skill-authoring", "draft_skill"),
    "tools_settings": ("tools_settings_authoring", "tool-authoring", "draft_tool"),
    "artifacts_settings": ("artifacts_settings_renderer_authoring", "artifact-authoring", "draft_artifact_renderer"),
}


AUTHORING_RESOURCES = frozenset(
    ref for _, skill, artifact in _SETTINGS_MODES.values() for ref in (("skill", skill), ("artifact", artifact))
)


def settings_authoring_resources(surface: str | None) -> frozenset[tuple[str, str]]:
    mode = _SETTINGS_MODES.get(surface) if surface is not None else None
    return frozenset() if mode is None else frozenset((("skill", mode[1]), ("artifact", mode[2])))


def settings_authoring_block(conversation: ConversationData) -> InlinePromptBlock | None:
    if conversation.origin_type not in {"embedded_chat", "user_chat"} or not conversation.origin_metadata:
        return None
    surface = conversation.origin_metadata.get("surface")
    mode = _SETTINGS_MODES.get(surface) if isinstance(surface, str) else None
    if mode is None:
        return None
    name, skill, artifact = mode
    return InlinePromptBlock(
        name=name,
        message="system",
        mode="cached",
        scope="conversation",
        body=f"For this Settings draft, load the assigned {skill} skill and follow its procedure for {artifact}. "
        "The user reviews and saves the draft in Settings.",
    )

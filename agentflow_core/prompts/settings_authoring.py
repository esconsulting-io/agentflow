"""Select Settings authoring instructions from the conversation's recorded origin."""

from agentflow_core.database.base import ConversationData
from agentflow_core.utils.inline_prompt_block import InlinePromptBlock

_SETTINGS_MODES = {
    "skills_settings": ("skills_settings_authoring", "skill-authoring", "draft_skill"),
    "tools_settings": ("tools_settings_authoring", "tool-authoring", "draft_tool"),
    "artifacts_settings": ("artifacts_settings_renderer_authoring", "artifact-authoring", "draft_artifact_renderer"),
    "agents_settings": ("agents_settings_authoring", "agent-authoring", "draft_agent"),
    "guardrails_settings": ("guardrails_settings_authoring", "guardrail-authoring", "draft_guardrail"),
    "knowledge_bases_settings": (
        "knowledge_bases_settings_authoring",
        "knowledge-base-authoring",
        "draft_knowledge_base",
    ),
}


def settings_authoring_block(conversation: ConversationData) -> InlinePromptBlock | None:
    if conversation.origin_type not in {"embedded_chat", "user_chat"} or not conversation.origin_metadata:
        return None
    surface = conversation.origin_metadata.get("surface")
    mode = _SETTINGS_MODES.get(surface) if isinstance(surface, str) else None
    if mode is None:
        return None
    name, skill, draft = mode
    return InlinePromptBlock(
        name=name,
        message="system",
        mode="cached",
        scope="conversation",
        body=(
            f"This editor requests an editable preview. Load {skill} and the {draft} specification. "
            "Read the creation schema with read_resource. Ask only for missing information needed to proceed. "
            f"Emit one {draft} and revise that draft in place on follow-up. "
            "The user registers it in the review panel. Do not call catalog mutation tools or claim it is saved."
        ),
    )

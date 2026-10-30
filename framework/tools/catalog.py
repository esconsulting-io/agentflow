"""Canonical tool catalog classification and new-agent defaults."""

from typing import Literal, cast

from framework.extensions.contributions import extension_contribution_registry
from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from tools.goals import GOAL_STATE_TOOL_NAMES

ToolSource = Literal["system", "mcp_server", "toolkit", "custom"]

SYSTEM_TOOL_SOURCE: ToolSource = "system"
MCP_SERVER_TOOL_SOURCE: ToolSource = "mcp_server"
TOOLKIT_TOOL_SOURCE: ToolSource = "toolkit"
CUSTOM_TOOL_SOURCE: ToolSource = "custom"
TOOL_SOURCE_VALUES = frozenset(
    {
        SYSTEM_TOOL_SOURCE,
        MCP_SERVER_TOOL_SOURCE,
        TOOLKIT_TOOL_SOURCE,
        CUSTOM_TOOL_SOURCE,
    }
)

SKILL_LOADER_TOOL_NAME = "load_skill"
ARTIFACT_LOADER_TOOL_NAME = "load_artifact_spec"

# This product default is not a tool type or an eligibility rule. Creation UIs
# preselect these tools and submit the user's exact final choice.
NEW_AGENT_DEFAULT_TOOL_NAMES = frozenset(
    {
        "ask_question",
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "get_current_conversation_link",
        "load_wiki",
        "move_wiki",
        "planning",
        "read_conversation",
        "recall_memory",
        "retrieval",
        "save_memory",
        "save_as_file",
        "search_current_conversation",
        "search_past_conversations",
        "search_web",
        "write_wiki",
    }
)

BASELINE_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    "get_cached_result": ("Conversation history",),
    "search_current_conversation": ("Conversation history",),
    "search_past_conversations": ("Conversation history",),
    "read_conversation": ("Conversation history",),
    "search_attachments": ("Attachments",),
    "read_file": ("Attachments",),
    "get_mention_context": ("Mentions",),
}

# These are execution playbooks, not a reverse index of every skill that uses
# a tool. For example, file export must not grant report-preparation guidance.
TOOL_REQUIRED_SKILLS: dict[str, tuple[str, ...]] = {
    "create_html_canvas": ("html-canvas",),
    "create_motion_html_canvas": ("motion-html-canvas",),
    "create_podcast_episode": ("podcast-production",),
    "planning": ("planning",),
}


TOOL_COMPANIONS = {
    **dict.fromkeys(TOOL_REQUIRED_SKILLS, (SKILL_LOADER_TOOL_NAME,)),
    "planning": ("update_plan", SKILL_LOADER_TOOL_NAME),
}
MCP_RESOURCE_TOOL_NAMES = ("list_mcp_resources", "read_mcp_resource")
GOAL_RUNTIME_TOOL_NAMES = GOAL_STATE_TOOL_NAMES - {"start_goal", "reopen_goal"}
RUN_RESOURCE_TOOL_LABELS = {
    "retrieval": ("Run knowledge bases",),
    "read_kb_document": ("Run knowledge bases",),
    "load_skill": ("Run skills", "Active goal"),
    "load_artifact_spec": ("Run artifacts",),
    **dict.fromkeys(GOAL_RUNTIME_TOOL_NAMES, ("Active goal",)),
}

RESOURCE_REQUIRED_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    **BASELINE_TOOL_LABELS,
    **dict.fromkeys(MCP_RESOURCE_TOOL_NAMES, ("MCP tools",)),
    "message_sub_agent": ("Sub-agents",),
    "get_sub_agent_progress": ("Sub-agents",),
    "stop_sub_agent": ("Sub-agents",),
    "message_parent": ("Parent agents",),
    **dict.fromkeys(KB_CAPABILITY_TOOL_NAMES, ("Knowledge bases",)),
    SKILL_LOADER_TOOL_NAME: ("Skills",),
    ARTIFACT_LOADER_TOOL_NAME: ("Artifacts",),
}


def validate_tool_source(value: object) -> ToolSource:
    """Return an exact persisted tool source or fail loudly."""
    if not isinstance(value, str) or value not in TOOL_SOURCE_VALUES:
        raise ValueError(f"source must be one of: {sorted(TOOL_SOURCE_VALUES)}")
    return cast(ToolSource, value)


def is_default_for_new_agent(tool_name: str) -> bool:
    return (
        tool_name in NEW_AGENT_DEFAULT_TOOL_NAMES
        or tool_name in extension_contribution_registry.new_agent_tool_recommendations()
    )


def required_for_resource_labels(tool_name: str) -> tuple[str, ...]:
    return RESOURCE_REQUIRED_TOOL_LABELS.get(tool_name, ())

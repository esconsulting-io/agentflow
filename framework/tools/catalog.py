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

PLANNING_TOOL_NAMES = ("planning", "update_plan")
SKILL_LOADER_TOOL_NAME = "load_skill"
ARTIFACT_LOADER_TOOL_NAME = "load_artifact_spec"
# Agents that can call a connected MCP server can also read the resources it publishes.
MCP_RESOURCE_TOOL_NAMES = ("list_mcp_resources", "read_mcp_resource")

# This product default is not a tool type or an eligibility rule. Creation UIs
# preselect these tools and submit the user's exact final choice.
NEW_AGENT_DEFAULT_TOOL_NAMES = frozenset(
    {
        "ask_question",
        "create_artifact",
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "get_cached_result",
        "get_sub_agent_progress",
        *GOAL_STATE_TOOL_NAMES,
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "message_parent",
        "message_sub_agent",
        "move_wiki",
        *PLANNING_TOOL_NAMES,
        "read_attachment",
        "read_conversation",
        "read_artifact",
        "update_artifact",
        "recall_memory",
        "retrieval",
        "save_memory",
        "search_attachments",
        "search_current_conversation",
        "search_past_conversations",
        "search_web",
        "stop_sub_agent",
        "write_wiki",
    }
)

RESOURCE_REQUIRED_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(KB_CAPABILITY_TOOL_NAMES, ("Knowledge bases",)),
    SKILL_LOADER_TOOL_NAME: ("Skills",),
    ARTIFACT_LOADER_TOOL_NAME: ("Artifacts",),
    **dict.fromkeys(MCP_RESOURCE_TOOL_NAMES, ("MCP servers",)),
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

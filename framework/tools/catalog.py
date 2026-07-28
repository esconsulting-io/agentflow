"""Canonical tool catalog classification and new-agent defaults."""

from typing import Literal, cast

from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES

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

# This is an ordered product default, not a tool type or an eligibility rule.
# Creation UIs preselect these tools and submit the user's exact final choice.
_SHARED_NEW_AGENT_DEFAULT_TOOL_NAMES = (
    "ask_question",
    "forget_memory",
    "get_cached_result",
    "get_current_conversation_link",
    "list_knowledge_bases",
    "load_artifact_spec",
    "load_skill",
    "read_conversation",
    "recall_memory",
    "retrieval",
    "resolve_users",
    "save_memory",
    "search_current_conversation",
    "search_past_conversations",
    "search_web",
)

NEW_AGENT_DEFAULT_TOOL_NAMES = (
    *_SHARED_NEW_AGENT_DEFAULT_TOOL_NAMES,
    *PLANNING_TOOL_NAMES,
)

RESOURCE_REQUIRED_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys(KB_CAPABILITY_TOOL_NAMES, ("Knowledge bases",)),
    SKILL_LOADER_TOOL_NAME: ("Skills",),
    ARTIFACT_LOADER_TOOL_NAME: ("Artifacts",),
}

NEW_SUB_AGENT_DEFAULT_TOOL_NAMES = (
    *_SHARED_NEW_AGENT_DEFAULT_TOOL_NAMES,
    "get_sub_agent_progress",
    "message_parent",
    "message_sub_agent",
    "stop_sub_agent",
)


def validate_tool_source(value: object) -> ToolSource:
    """Return an exact persisted tool source or fail loudly."""
    if not isinstance(value, str) or value not in TOOL_SOURCE_VALUES:
        raise ValueError(f"source must be one of: {sorted(TOOL_SOURCE_VALUES)}")
    return cast(ToolSource, value)


def is_default_for_new_agent(tool_name: str) -> bool:
    return tool_name in NEW_AGENT_DEFAULT_TOOL_NAMES


def is_default_for_new_sub_agent(tool_name: str) -> bool:
    return tool_name in NEW_SUB_AGENT_DEFAULT_TOOL_NAMES


def required_for_resource_labels(tool_name: str) -> tuple[str, ...]:
    return RESOURCE_REQUIRED_TOOL_LABELS.get(tool_name, ())

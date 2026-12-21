"""Canonical tool catalog classification and new-agent defaults."""

from collections.abc import Mapping, Sequence
from typing import Literal, Protocol, cast

from framework.connections.requirements import Connection
from framework.goals import GOAL_STATE_TOOL_NAMES
from framework.utils.startup_slot import StartupSlot

KB_CAPABILITY_TOOL_NAMES = ("retrieval", "read_kb_document", "view_file")
LOCKED_ARGUMENTS_KEY = "locked_arguments"
BOUND_ARGUMENTS_KEY = "bound_arguments"


class ToolResources(Protocol):
    """Only the declared dependencies are needed to compose a run's resource graph."""

    @property
    def name(self) -> str: ...

    @property
    def required_skills(self) -> frozenset[str]: ...

    @property
    def required_artifacts(self) -> frozenset[str]: ...


class ConnectedTool(Protocol):
    @property
    def connection_requirements(self) -> Sequence[Connection]: ...


class RegisteredTools(Protocol):
    """Live view of code declarations and tenant state, installed when the registry loads."""

    def list_all_tools(self) -> Sequence[ToolResources]: ...

    def get_tool(self, name_or_id: str) -> ConnectedTool | None: ...

    def invalidate_tenant_state(self) -> None: ...


registered_tools: StartupSlot[RegisteredTools] = StartupSlot(missing="The global tool registry has not been loaded")


def tool_resource_declarations() -> Sequence[ToolResources]:
    """Before the registry exists there are no code tools. Read fresh declarations after each registration."""
    registry = registered_tools.value
    return registry.list_all_tools() if registry is not None else ()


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
AGENT_MESSAGE_TOOL_NAME = "message_agent"
ARTIFACT_LOADER_TOOL_NAME = "load_artifact_spec"
# An agent that authors an artifact type revises it in place; update_artifact is the only revision path.
ARTIFACT_EDITOR_TOOL_NAMES = ("read_artifact", "update_artifact")
# Agents that can call a connected MCP server can also read the resources it publishes.
MCP_RESOURCE_TOOL_NAMES = ("list_mcp_resources", "read_mcp_resource")

# This product default is not a tool type or an eligibility rule. Creation UIs
# preselect these tools and submit the user's exact final choice. Tools that a
# capability requires (baseline, sub-agent, parent, KB, skill and artifact
# loaders) are derived from the dependency graph instead of preselected here.
# ``search_users`` is an extension tool; a name with no registered tool selects nothing.
NEW_AGENT_DEFAULT_TOOL_NAMES = frozenset(
    {
        "ask_question",
        "suggest_integrations",
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "load_wiki",
        "move_wiki",
        "read_artifact",
        "read_conversation",
        AGENT_MESSAGE_TOOL_NAME,
        "recall_memory",
        "save_as_file",
        "save_memory",
        "search_current_conversation",
        "search_past_conversations",
        "search_users",
        "search_web",
        "update_artifact",
        "write_wiki",
    }
)

BASELINE_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    "get_current_time": ("Current time",),
    "get_cached_result": ("Conversation history",),
    "search_current_conversation": ("Conversation history",),
    "search_past_conversations": ("Conversation history",),
    "read_conversation": ("Conversation history",),
    "search_attachments": ("Attachments",),
    "search_attachment_text": ("Attachments",),
    "read_attachment": ("Attachments",),
    "get_mention_context": ("Mentions",),
}
# Baseline tools an agent's tool defaults may withhold through ``excluded_baseline_tool_names``.
# Every agent keeps ``get_cached_result``: a tool result trimmed to the context budget is paged back through it.
EXCLUDABLE_BASELINE_TOOL_NAMES = frozenset(BASELINE_TOOL_LABELS) - {"get_cached_result"}
# Withheld baseline tools by agent name: the contribution registry's read view, refreshed on every change to it.
baseline_tool_exclusions_view: StartupSlot[Mapping[str, frozenset[str]]] = StartupSlot(
    missing="Baseline tool exclusions are read before the extension contribution registry is created"
)

# Tools another tool cannot work without. ``resource_dependencies.tool_companions``
# adds ``load_skill`` for every tool that declares ``@tool(required_skills=...)``.
TOOL_COMPANIONS: dict[str, tuple[str, ...]] = {
    "planning": ("read_artifact", "update_artifact"),
    "retrieval": ("read_kb_document",),
}
# Event discovery is a shared read-only capability, not goal state. Goal waits
# include it at runtime; other workflows can assign it independently.
GOAL_RUNTIME_TOOL_NAMES = (GOAL_STATE_TOOL_NAMES - {"start_goal", "reopen_goal"}) | {"search_workflow_events"}
RUN_RESOURCE_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    "retrieval": ("Run knowledge bases",),
    "read_kb_document": ("Run knowledge bases",),
    SKILL_LOADER_TOOL_NAME: ("Run skills", "Active goal"),
    ARTIFACT_LOADER_TOOL_NAME: ("Run artifacts",),
    **dict.fromkeys(GOAL_RUNTIME_TOOL_NAMES, ("Active goal",)),
}

SUB_AGENT_CONTROL_TOOL_NAMES = (
    "message_agent",
    "get_agent_progress",
    "stop_agent",
    "message_sub_agent",
    "get_sub_agent_progress",
    "stop_sub_agent",
)
PARENT_AGENT_TOOL_NAMES = ("message_agent", "message_parent", "wait_for_event")

# Stable editor inputs. The same tool sets drive tenant convergence. Labels
# are display text only: a single tool can have several independent owners.
ToolRequirementSource = Literal[
    "baseline", "sub_agents", "parent_agents", "knowledge_bases", "skills", "authored_artifacts", "mcp_servers"
]
_REQUIREMENT_GROUPS: dict[ToolRequirementSource, tuple[tuple[str, ...], str]] = {
    "sub_agents": (SUB_AGENT_CONTROL_TOOL_NAMES, "Sub-agents"),
    "parent_agents": (PARENT_AGENT_TOOL_NAMES, "Parent agents"),
    "knowledge_bases": (KB_CAPABILITY_TOOL_NAMES, "Knowledge bases"),
    "skills": ((SKILL_LOADER_TOOL_NAME,), "Skills"),
    "authored_artifacts": ((ARTIFACT_LOADER_TOOL_NAME, *ARTIFACT_EDITOR_TOOL_NAMES), "Artifacts"),
    "mcp_servers": (MCP_RESOURCE_TOOL_NAMES, "MCP servers"),
}


def tool_requirement_sources(name: str) -> list[ToolRequirementSource]:
    if name in BASELINE_TOOL_LABELS:
        return ["baseline"]
    return [key for key, (names, _) in _REQUIREMENT_GROUPS.items() if name in names]


RESOURCE_REQUIRED_TOOL_LABELS: dict[str, tuple[str, ...]] = {
    **BASELINE_TOOL_LABELS,
    **{name: (label,) for names, label in _REQUIREMENT_GROUPS.values() for name in names},
    AGENT_MESSAGE_TOOL_NAME: ("Agent collaboration",),
}


def validate_tool_source(value: object) -> ToolSource:
    """Return an exact persisted tool source or fail loudly."""
    if not isinstance(value, str) or value not in TOOL_SOURCE_VALUES:
        raise ValueError(f"source must be one of: {sorted(TOOL_SOURCE_VALUES)}")
    return cast(ToolSource, value)


def is_default_for_new_agent(tool_name: str) -> bool:
    return tool_name in NEW_AGENT_DEFAULT_TOOL_NAMES


def required_for_resource_labels(tool_name: str) -> tuple[str, ...]:
    return RESOURCE_REQUIRED_TOOL_LABELS.get(tool_name, ())

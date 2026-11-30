"""System-owned initial tool assignments for bundled agents.

Tool modules define tools. This consumer-side manifest defines which bundled
agents receive seed-owned assignments during tenant convergence.

Normal agent entries compose the shared tiers below with agent-specific
additions so each tool name appears once: ``_DEFAULT_AGENT_TOOLS`` is the base and
``_DOMAIN_AGENT_TOOLS`` removes web search and wiki page maintenance from specialists.
Internal execution agents with narrower contracts declare their exact tools instead.

Capability-required tools are not listed here: the resource dependency graph
(``framework/services/agent_tool_requirements.py``) grants baseline conversation,
attachment and mention tools to every agent, sub-agent controls to parents,
``message_agent`` to collaborating agents, KB/skill/artifact loaders to their consumers,
``create_artifact`` to holders of a capability that needs an artifact id mid-turn,
and goal runtime tools to active goal runs.
"""

from config.settings import AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED, MAIN_AGENT_NAME
from framework.connections.providers import enabled_connection_provider_agent_tools
from framework.extensions.contributions import extension_contribution_registry

_DEFAULT_AGENT_TOOLS = frozenset(
    {
        "ask_question",
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "move_wiki",
        "read_conversation",
        "message_agent",
        "read_artifact",
        "interact_artifact",
        "update_artifact",
        "recall_memory",
        "save_memory",
        "search_current_conversation",
        "search_past_conversations",
        "search_web",
        "write_wiki",
    }
)

# Specialists keep write_wiki, where save_memory sends rich multi-paragraph knowledge, and load_wiki, which lists
# existing pages (and enables the available_wiki block) so a write does not collide with or duplicate one.
_DOMAIN_AGENT_EXCLUDED_TOOL_NAMES = frozenset(
    {
        "delete_wiki",
        "edit_wiki",
        "move_wiki",
        "search_web",
    }
)

_DOMAIN_AGENT_TOOLS = _DEFAULT_AGENT_TOOLS - _DOMAIN_AGENT_EXCLUDED_TOOL_NAMES

SYSTEM_AGENT_TOOL_DEFAULTS: dict[str, frozenset[str]] = {
    MAIN_AGENT_NAME: _DEFAULT_AGENT_TOOLS
    | {
        "edit_file",
        "edit_settings",
        "get_url_context",
        "list_models",
        "model_council",
        "planning",
        "python_analysis",
        "read_settings",
        "reopen_goal",
        "save_as_file",
        "start_goal",
        "view_file",
        "write_file",
    },
    "DefaultSubAgent": _DEFAULT_AGENT_TOOLS,
    # ArtifactAuthorAgent is a purpose-built authoring agent. It only needs a
    # small set of context tools: search and read conversations, load
    # artifact specs and skills, search the web/wiki for
    # reference material, recall memory, and revise its own draft with
    # update_artifact. Knowledge-base tools come from the dependency graph
    # once a KB is assigned to it. It MUST NOT receive tools that render or
    # export artifacts (no html_canvas / motion_html_canvas / write_file /
    # save_as_file / etc.).
    "ArtifactAuthorAgent": frozenset(
        {
            "load_artifact_spec",
            "load_skill",
            "load_wiki",
            "read_conversation",
            "read_artifact",
            "interact_artifact",
            "recall_memory",
            "search_current_conversation",
            "search_past_conversations",
            "search_web",
            "update_artifact",
        }
    ),
    # The council is an internal tool implementation, not a normal delegated
    # worker. Keep its catalog exactly aligned with its read-only prompt;
    # knowledge-base tools come from the dependency graph once a KB is assigned
    # to it, and the baseline ``get_cached_result`` reads truncated
    # ``get_url_context`` results back.
    "ModelCouncilAgent": frozenset({"get_url_context", "search_web"}),
    "ResearchAgent": _DOMAIN_AGENT_TOOLS
    | {
        "get_url_context",
        "list_models",
        "search_web",
    },
    "SlackAgent": _DOMAIN_AGENT_TOOLS,
}


def get_system_agent_tool_defaults() -> dict[str, frozenset[str]]:
    """Return bundled defaults plus enabled connection providers' tool bindings and extension contributions."""
    combined = dict(SYSTEM_AGENT_TOOL_DEFAULTS)
    if AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED:
        from tools.dev_fixtures.sales import SALES_FIXTURE_TOOL_NAMES

        combined[MAIN_AGENT_NAME] = combined[MAIN_AGENT_NAME] | SALES_FIXTURE_TOOL_NAMES
    for agent_name, tool_names in enabled_connection_provider_agent_tools().items():
        combined[agent_name] = combined.get(agent_name, frozenset()) | tool_names
    for agent_name, tool_names in extension_contribution_registry.agent_tool_defaults().items():
        combined[agent_name] = combined.get(agent_name, frozenset()) | tool_names
    return combined


def validate_system_agent_tool_defaults(registered_tool_names: set[str]) -> None:
    """Fail startup when a bundled agent references an unknown tool."""
    defaults = get_system_agent_tool_defaults()
    unknown_by_agent = {
        agent_name: sorted(tool_names - registered_tool_names)
        for agent_name, tool_names in defaults.items()
        if tool_names - registered_tool_names
    }
    if unknown_by_agent:
        raise ValueError(f"System agent tool defaults reference unknown tools: {unknown_by_agent}")

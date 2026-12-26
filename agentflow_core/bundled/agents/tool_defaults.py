"""System-owned initial tool assignments for bundled agents.

Tool modules define tools. This consumer-side manifest defines which bundled
agents receive seed-owned assignments during tenant convergence.

Normal agent entries compose the shared tiers below with agent-specific
additions so each tool name appears once: ``_DEFAULT_AGENT_TOOLS`` is the base and
``_DOMAIN_AGENT_TOOLS`` removes web search and wiki page maintenance from specialists.
Internal execution agents with narrower contracts declare their exact tools instead.

Capability-required tools are not listed here: the resource dependency graph
(``framework/agent_tool_requirements.py``) grants baseline conversation,
attachment and mention tools to every agent except those
``SYSTEM_AGENT_BASELINE_TOOL_EXCLUSIONS`` withholds, sub-agent controls to parents,
``message_agent`` to collaborating agents, KB/skill/artifact loaders to their consumers,
and goal runtime tools to active goal runs.
"""

from agentflow_core.bundled.tools.dev_fixtures.sales_names import SALES_FIXTURE_TOOL_NAMES
from agentflow_core.config.agent_identity import MAIN_AGENT_NAME
from agentflow_core.config.settings import AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED
from agentflow_core.connections.providers import enabled_connection_provider_agent_tools
from agentflow_core.extensions.contributions import extension_contribution_registry

_DEFAULT_AGENT_TOOLS = frozenset(
    {
        "ask_question",
        "suggest_integrations",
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
    "ResourceAuthorAgent": frozenset(
        {
            "read_settings",
            "edit_settings",
            "read_resource",
            "create_resource",
            "update_resource",
            "delete_resource",
            "load_skill",
            "load_artifact_spec",
            "read_artifact",
            "update_artifact",
            "read_conversation",
        }
    ),
    "EvalImproverAgent": frozenset(
        {
            "agentflow_get",
            "agentflow_get_table",
            "python_analysis",
            "inspect_evaluation",
            "launch_eval_run",
            "replay_eval_run",
            "prepare_judge_evaluation",
            "wait_for_eval_run",
            "apply_configuration",
            "rollback_configuration",
        }
    ),
    "ResearchAgent": _DOMAIN_AGENT_TOOLS
    | {
        "get_url_context",
        "list_models",
        "search_web",
    },
    "SlackAgent": _DOMAIN_AGENT_TOOLS,
}


# Baseline tools a bundled agent never uses, withheld so their schemas do not ride along on every turn.
# The eval improver reads evaluation data through the API and takes no file uploads or past-chat recall.
SYSTEM_AGENT_BASELINE_TOOL_EXCLUSIONS: dict[str, frozenset[str]] = {
    "EvalImproverAgent": frozenset(
        {
            "read_attachment",
            "search_attachment_text",
            "search_attachments",
            "search_past_conversations",
        }
    ),
}


def register_system_agent_tool_defaults() -> None:
    """Contribute this package's assignments through the shared composition registry."""
    for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items():
        extension_contribution_registry.register_agent_tool_defaults(
            agent_name,
            tool_names,
            excluded_baseline_tool_names=SYSTEM_AGENT_BASELINE_TOOL_EXCLUSIONS.get(agent_name, frozenset()),
        )


def get_system_agent_tool_defaults() -> dict[str, frozenset[str]]:
    """Return bundled defaults plus enabled connection providers' tool bindings and extension contributions."""
    combined = dict(SYSTEM_AGENT_TOOL_DEFAULTS)
    if AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED:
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

"""System-owned initial tool assignments for bundled agents.

Tool modules define tools. This consumer-side manifest defines which bundled
agents receive seed-owned assignments during tenant convergence.

Normal agent entries compose the shared tiers below with agent-specific
additions so each tool name appears once: ``_DEFAULT_AGENT_TOOLS`` is the base,
``_DEFAULT_SUB_AGENT_TOOLS`` layers the sub-agent-only tools on top, and
``_DOMAIN_AGENT_TOOLS`` removes web search and wiki page maintenance from specialists.
``GOAL_STATE_TOOL_NAMES`` carries the goal lifecycle/wait surface. Internal execution
agents with narrower contracts declare their exact tools instead.
"""

from config.settings import AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED, MAIN_AGENT_NAME
from framework.extensions.contributions import extension_contribution_registry
from framework.tools.catalog import PLANNING_TOOL_NAMES
from tools.goals import GOAL_STATE_TOOL_NAMES

_DEFAULT_AGENT_TOOLS = frozenset(
    {
        "ask_question",
        "create_artifact",
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "get_cached_result",
        "get_mention_context",
        "get_sub_agent_progress",
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "move_wiki",
        "message_sub_agent",
        "read_attachment",
        "read_conversation",
        "read_artifact",
        "interact_artifact",
        "update_artifact",
        "recall_memory",
        "save_memory",
        "search_attachments",
        "search_current_conversation",
        "search_past_conversations",
        "search_web",
        "stop_sub_agent",
        "write_wiki",
    }
)

_DEFAULT_SUB_AGENT_TOOLS = _DEFAULT_AGENT_TOOLS | frozenset({"message_parent"})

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

_DOMAIN_AGENT_TOOLS = _DEFAULT_SUB_AGENT_TOOLS - _DOMAIN_AGENT_EXCLUDED_TOOL_NAMES

SYSTEM_AGENT_TOOL_DEFAULTS: dict[str, frozenset[str]] = {
    MAIN_AGENT_NAME: _DEFAULT_AGENT_TOOLS
    | frozenset(PLANNING_TOOL_NAMES)
    | GOAL_STATE_TOOL_NAMES
    | {
        "calculator",
        "create_html_canvas",
        "create_motion_html_canvas",
        "create_podcast_episode",
        "edit_file",
        "edit_settings",
        "forecast_timeseries",
        "get_current_weather",
        "get_url_context",
        "get_user_location",
        "get_weather_forecast",
        "get_youtube_transcript",
        "list_youtube_videos",
        "model_council",
        "model_election",
        "view_slides",
        "read_kb_document",
        "read_settings",
        "retrieval",
        "save_as_file",
        "search_youtube_videos",
        "write_file",
    },
    "DefaultSubAgent": _DEFAULT_SUB_AGENT_TOOLS,
    # ArtifactAuthorAgent is a purpose-built authoring agent. It only needs a
    # small set of context and validation tools: search and read conversations, load
    # artifact specs and skills, validate A2MDX drafts, search the web/wiki for
    # reference material, and recall memory. Knowledge-base tools come from
    # KB-capability convergence once a KB is assigned to it. It MUST NOT
    # receive tools that can render or write artifacts (no html_canvas /
    # motion_html_canvas / write_file / save_as_file / etc.).
    "ArtifactAuthorAgent": frozenset(
        {
            "get_cached_result",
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
            "validate_artifact",
        }
    ),
    # The council is an internal tool implementation, not a normal delegated
    # worker. Keep its catalog exactly aligned with its read-only prompt;
    # knowledge-base tools come from KB-capability convergence once a KB is
    # assigned to it. ``get_cached_result`` is part of that read-only surface:
    # ``get_url_context`` can exceed the tool-result budget, and the truncated
    # preview envelope names ``get_cached_result`` as the way to read the rest.
    "ModelCouncilAgent": frozenset({"get_cached_result", "get_url_context", "search_web"}),
    "ResearchAgent": _DOMAIN_AGENT_TOOLS
    | {
        "deep_research",
        "get_url_context",
        "search_web",
    },
    "SlackAgent": _DOMAIN_AGENT_TOOLS,
}


def get_system_agent_tool_defaults() -> dict[str, frozenset[str]]:
    """Return bundled defaults plus configured extension contributions."""
    combined = dict(SYSTEM_AGENT_TOOL_DEFAULTS)
    if AGENTFLOW_DATA_VIEW_FIXTURE_TOOLS_ENABLED:
        from tools.dev_fixtures.sales import SALES_FIXTURE_TOOL_NAMES

        combined[MAIN_AGENT_NAME] = combined[MAIN_AGENT_NAME] | SALES_FIXTURE_TOOL_NAMES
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

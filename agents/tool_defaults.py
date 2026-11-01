"""System-owned initial tool assignments for bundled agents.

Tool modules define tools. This consumer-side manifest defines which bundled
agents receive seed-owned assignments during tenant convergence.

Normal agent entries compose the shared tiers below with agent-specific
additions so each tool name appears once: ``_DEFAULT_AGENT_TOOLS`` is the base,
``_DEFAULT_SUB_AGENT_TOOLS`` layers the sub-agent-only tools on top, and
``_DOMAIN_AGENT_TOOLS`` removes general web/wiki access from specialists.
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
        "get_current_conversation_link",
        "get_mention_context",
        "get_sub_agent_progress",
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "move_wiki",
        "message_sub_agent",
        "read_conversation",
        "read_artifact",
        "interact_artifact",
        "update_artifact",
        "recall_memory",
        "save_memory",
        "search_current_conversation",
        "search_past_conversations",
        "search_web",
        "stop_sub_agent",
        "write_wiki",
    }
)

_DEFAULT_SUB_AGENT_TOOLS = _DEFAULT_AGENT_TOOLS | frozenset({"message_parent"})

_WEB_WIKI_TOOL_NAMES = frozenset(
    {
        "delete_wiki",
        "edit_wiki",
        "load_wiki",
        "move_wiki",
        "search_web",
        "write_wiki",
    }
)

_DOMAIN_AGENT_TOOLS = _DEFAULT_SUB_AGENT_TOOLS - _WEB_WIKI_TOOL_NAMES

SYSTEM_AGENT_TOOL_DEFAULTS: dict[str, frozenset[str]] = {
    MAIN_AGENT_NAME: _DEFAULT_AGENT_TOOLS
    | frozenset(PLANNING_TOOL_NAMES)
    | GOAL_STATE_TOOL_NAMES
    | {
        "calculator",
        "convert_text_to_structured_data",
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
        "list_directory",
        "list_youtube_videos",
        "model_council",
        "model_election",
        "read_file",
        "read_kb_document",
        "read_settings",
        "retrieval",
        "save_as_file",
        "search_attachments",
        "search_youtube_videos",
        "write_file",
    },
    "DefaultSubAgent": _DEFAULT_SUB_AGENT_TOOLS,
    "ResourceAuthorAgent": frozenset(
        {
            "get_cached_result",
            "load_skill",
            "load_artifact_spec",
            "read_conversation",
            "read_artifact",
            "interact_artifact",
            "update_artifact",
            "read_file",
            "search_attachments",
        }
    ),
    # ArtifactAuthorAgent is a purpose-built authoring agent. It only needs a
    # small set of read-only context tools: read the conversation, load
    # artifact specs and skills, search the web/wiki for reference material,
    # and recall memory. It MUST NOT receive any tool
    # that could be misused to "render" the artifact (no html_canvas /
    # motion_html_canvas / create_artifact / write_file / save_as_file / etc.).
    "ArtifactAuthorAgent": frozenset(
        {
            "get_cached_result",
            "get_current_conversation_link",
            "load_artifact_spec",
            "load_skill",
            "load_wiki",
            "read_conversation",
            "read_artifact",
            "interact_artifact",
            "recall_memory",
            "retrieval",
            "search_web",
        }
    ),
    # The council is an internal tool implementation, not a normal delegated
    # worker. Keep its catalog exactly aligned with its read-only prompt.
    "ModelCouncilAgent": frozenset({"get_url_context", "retrieval", "search_web"}),
    "ResearchAgent": _DOMAIN_AGENT_TOOLS
    | {
        "deep_research",
        "get_url_context",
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

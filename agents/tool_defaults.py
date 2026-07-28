"""System-owned initial tool assignments for bundled agents.

Tool modules define tools. This consumer-side manifest defines which bundled
agents receive seed-owned assignments during tenant convergence.

Normal agent entries compose the shared tiers below with agent-specific
additions so each tool name appears once: ``_DEFAULT_AGENT_TOOLS`` is the base,
``_DEFAULT_SUB_AGENT_TOOLS`` layers the sub-agent-only tools on top, and
``_DOMAIN_AGENT_TOOLS`` removes general web/wiki access from specialists.
``_GOAL_TOOLS`` carries the goal lifecycle/wait surface. Internal execution
agents with narrower contracts declare their exact tools instead.
"""

from collections.abc import Iterable

from config.settings import MAIN_AGENT_NAME
from framework.tools.catalog import PLANNING_TOOL_NAMES

_DEFAULT_AGENT_TOOLS = frozenset(
    {
        "ask_question",
        "delete_wiki",
        "edit_wiki",
        "find_slack_users",
        "forget_memory",
        "get_cached_result",
        "get_current_conversation_link",
        "get_sub_agent_progress",
        "list_slack_channels",
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "message_sub_agent",
        "read_conversation",
        "recall_memory",
        "resolve_users",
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
        "search_web",
        "write_wiki",
    }
)

_DOMAIN_AGENT_TOOLS = _DEFAULT_SUB_AGENT_TOOLS - _WEB_WIKI_TOOL_NAMES

_GOAL_TOOLS = frozenset(
    {
        "cancel_wait",
        "checkpoint_goal",
        "complete_goal",
        "delay",
        "list_goal_wait_events",
        "reopen_goal",
        "start_goal",
        "update_goal",
        "update_goal_criteria",
        "update_goal_journal",
        "wait_for_any",
        "wait_for_artifact_response",
        "wait_until",
    }
)

SYSTEM_AGENT_TOOL_DEFAULTS: dict[str, frozenset[str]] = {
    MAIN_AGENT_NAME: _DEFAULT_AGENT_TOOLS
    | frozenset(PLANNING_TOOL_NAMES)
    | _GOAL_TOOLS
    | {
        "account_summary",
        "add_slack_reaction",
        "calculator",
        "company_news",
        "convert_text_to_structured_data",
        "create_automation",
        "create_html_canvas",
        "create_linear_issue",
        "create_meeting",
        "create_motion_html_canvas",
        "create_podcast_episode",
        "create_task",
        "delete_automation",
        "edit_file",
        "generate_account_recommendations",
        "get_account_activity_timeline",
        "get_account_health",
        "get_automation",
        "get_churn_likelihood",
        "get_contact_activity_timeline",
        "get_current_weather",
        "get_opportunity_activity_timeline",
        "get_slack_channel_history",
        "get_slack_thread_replies",
        "get_url_context",
        "get_user_location",
        "get_weather_forecast",
        "get_youtube_transcript",
        "launch_automation",
        "list_automation_events",
        "list_automations",
        "list_directory",
        "list_knowledge_bases",
        "list_views",
        "list_youtube_videos",
        "make_call",
        "meeting_purposes",
        "model_council",
        "model_election",
        "pause_automation",
        "post_meeting_notes_to_slack",
        "read_file",
        "read_kb_document",
        "resume_automation",
        "retrieval",
        "run_automation_now",
        "save_as_file",
        "search_attachments",
        "search_slack_messages",
        "search_youtube_videos",
        "send_email",
        "send_slack_dm",
        "send_slack_message",
        "update_automation",
        "write_file",
    },
    "DefaultSubAgent": _DEFAULT_SUB_AGENT_TOOLS,
    "EmailsAgent": _DOMAIN_AGENT_TOOLS
    | {
        "email_threads",
        "emails",
        "get_account_information",
        "get_contact_information",
        "get_email",
        "get_email_attachment",
        "get_opportunity_information",
        "get_thread_participants",
        "manage_email",
        "send_email",
    },
    "MeetingsAgent": _DOMAIN_AGENT_TOOLS
    | {
        "check_availability",
        "delete_meeting",
        "edit_meeting_purpose",
        "get_account_information",
        "get_contact_information",
        "get_meeting_note",
        "get_opportunity_information",
        "get_transcript",
        "get_transcript_summary",
        "manage_recording_bot",
        "meeting_purposes",
        "search_meetings",
        "search_transcripts",
        "update_meeting",
    },
    # The council is an internal tool implementation, not a normal delegated
    # worker. Keep its catalog exactly aligned with its read-only prompt.
    "ModelCouncilAgent": frozenset({"get_url_context", "list_knowledge_bases", "retrieval", "search_web"}),
    "RecordsAgent": _DOMAIN_AGENT_TOOLS
    | {
        "batch_create_records",
        "batch_delete_records",
        "batch_update_records",
        "create_custom_field",
        "create_record",
        "delete_record",
        "describe_picklist",
        "get_account_information",
        "get_contact_information",
        "get_opportunity_information",
        "get_record",
        "get_record_fields",
        "get_view",
        "list_custom_object_schemas",
        "list_records",
        "list_views",
        "record_metric_drilldown",
        "search_custom_objects",
        "search_records",
        "update_account_owner",
        "update_contact_account",
        "update_record",
        "update_record_field",
    },
    "ResearchAgent": _DOMAIN_AGENT_TOOLS
    | {
        "deep_research",
        "get_company_filings_sec",
        "get_company_news_newsapi",
        "get_company_technology_stack",
        "get_url_context",
        "search_company_job_postings",
        "search_company_opencorporates",
        "search_company_reddit",
        "search_company_x_mentions",
    },
    "SlackAgent": _DOMAIN_AGENT_TOOLS
    | {
        "get_slack_channel_history",
        "get_slack_thread_replies",
        "search_slack_messages",
    },
    "SnowflakeAgent": _DOMAIN_AGENT_TOOLS
    | {"describe_table", "execute_sql", "list_schemas", "search_tables", "validate_sql"},
    "TasksAgent": _DOMAIN_AGENT_TOOLS | {"delete_task", "get_task", "list_tasks", "set_task_completion", "update_task"},
}


def extend_system_agent_tool_defaults(agent_name: str, tool_names: Iterable[str]) -> None:
    """Extend a consumer's defaults after verifying every tool is registered by name."""
    additions = frozenset(tool_names)
    if not additions:
        raise ValueError("tool_names must not be empty")
    if any(not isinstance(name, str) or not name for name in additions):
        raise ValueError("tool_names must contain non-empty strings")
    from framework.registry import tool_registry

    # ``get_tool`` matches by name OR id, so a UUID would pass here yet poison the
    # name-based manifest and fail every later tenant sync. Require an exact
    # name match so only real tool names extend the defaults.
    def _is_registered_by_name(name: str) -> bool:
        tool = tool_registry.get_tool(name)
        return tool is not None and getattr(tool, "name", None) == name

    unknown_names = sorted(name for name in additions if not _is_registered_by_name(name))
    if unknown_names:
        raise ValueError(f"Cannot add unknown system agent tool defaults: {unknown_names}")
    SYSTEM_AGENT_TOOL_DEFAULTS[agent_name] = SYSTEM_AGENT_TOOL_DEFAULTS.get(agent_name, frozenset()) | additions


def validate_system_agent_tool_defaults(registered_tool_names: set[str]) -> None:
    """Fail startup when a bundled agent references an unknown tool."""
    unknown_by_agent = {
        agent_name: sorted(tool_names - registered_tool_names)
        for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items()
        if tool_names - registered_tool_names
    }
    if unknown_by_agent:
        raise ValueError(f"System agent tool defaults reference unknown tools: {unknown_by_agent}")

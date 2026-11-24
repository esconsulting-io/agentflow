from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from config.settings import MAIN_AGENT_NAME

_DOMAIN_AGENT_NAMES = frozenset(
    {
        "ResearchAgent",
        "SlackAgent",
    }
)

_WEB_WIKI_MAINTENANCE_TOOL_NAMES = frozenset(
    {
        "delete_wiki",
        "edit_wiki",
        "move_wiki",
        "search_web",
    }
)
_WIKI_WRITE_TOOL_NAMES = frozenset({"load_wiki", "write_wiki"})


def test_domain_agent_defaults_exclude_web_and_wiki_maintenance_without_changing_other_agent_roles() -> None:
    for agent_name in _DOMAIN_AGENT_NAMES:
        allowed_web_tools = {"search_web"} if agent_name == "ResearchAgent" else set()
        assert SYSTEM_AGENT_TOOL_DEFAULTS[agent_name] & _WEB_WIKI_MAINTENANCE_TOOL_NAMES == allowed_web_tools
        # save_memory's description sends rich knowledge to write_wiki; load_wiki lists the existing pages.
        assert SYSTEM_AGENT_TOOL_DEFAULTS[agent_name] >= _WIKI_WRITE_TOOL_NAMES | {"save_memory"}
    assert {"search_web", "get_url_context"} <= SYSTEM_AGENT_TOOL_DEFAULTS["ResearchAgent"]
    assert "deep_research" not in SYSTEM_AGENT_TOOL_DEFAULTS["ResearchAgent"]

    all_web_wiki_tools = _WEB_WIKI_MAINTENANCE_TOOL_NAMES | _WIKI_WRITE_TOOL_NAMES
    assert SYSTEM_AGENT_TOOL_DEFAULTS[MAIN_AGENT_NAME] >= all_web_wiki_tools
    assert SYSTEM_AGENT_TOOL_DEFAULTS["DefaultSubAgent"] >= all_web_wiki_tools
    assert "search_web" in SYSTEM_AGENT_TOOL_DEFAULTS["ModelCouncilAgent"]


def test_special_purpose_utility_tools_are_catalog_opt_ins_not_bundled_defaults() -> None:
    opt_in_tool_names = {
        "calculator",
        "forecast_timeseries",
        "get_current_weather",
        "get_user_location",
        "get_weather_forecast",
        "get_youtube_transcript",
        "list_youtube_videos",
        "search_youtube_videos",
    }

    assert all(opt_in_tool_names.isdisjoint(tool_names) for tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.values())
    assert "python_analysis" in SYSTEM_AGENT_TOOL_DEFAULTS[MAIN_AGENT_NAME]


def test_every_bundled_agent_can_read_a_result_it_is_told_to_read() -> None:
    """An over-budget result names ``get_cached_result``; the dependency graph grants it to every agent."""
    from framework.tools.catalog import BASELINE_TOOL_LABELS

    assert BASELINE_TOOL_LABELS["get_cached_result"] == ("Conversation history",)
    assert not any("get_cached_result" in tool_names for tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.values())


def test_artifact_validation_tool_is_scoped_to_the_author_agent() -> None:
    agents_with_validation = {
        agent_name for agent_name, tools in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "validate_artifact" in tools
    }

    assert agents_with_validation == {"ArtifactAuthorAgent"}


def test_extension_owned_record_tools_are_not_core_defaults() -> None:
    assert all("list_views" not in tool_names for tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.values())


def test_extension_owned_task_tools_are_not_core_defaults() -> None:
    task_tool_names = {
        "create_linear_issue",
        "create_task",
        "delete_task",
        "get_task",
        "list_tasks",
        "set_task_completion",
        "update_task",
    }

    assert all(task_tool_names.isdisjoint(tool_names) for tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.values())


def test_extension_owned_email_and_meeting_tools_are_not_core_defaults() -> None:
    tool_names = {
        "check_availability",
        "create_meeting",
        "delete_meeting",
        "edit_meeting_purpose",
        "email_threads",
        "emails",
        "get_email",
        "get_email_attachment",
        "get_meeting_note",
        "get_thread_participants",
        "get_transcript",
        "get_transcript_summary",
        "manage_email",
        "manage_recording_bot",
        "meeting_purposes",
        "search_meetings",
        "search_transcripts",
        "send_email",
        "update_meeting",
    }

    assert all(tool_names.isdisjoint(defaults) for defaults in SYSTEM_AGENT_TOOL_DEFAULTS.values())


def test_extension_owned_slack_tools_are_not_core_defaults() -> None:
    slack_tool_names = {
        "delete_slack_message",
        "read_slack_conversation",
        "search_slack_conversations",
        "search_slack_messages",
        "search_slack_users",
        "send_slack_message",
        "set_slack_reaction",
        "update_slack_message",
    }

    assert all(slack_tool_names.isdisjoint(tool_names) for tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.values())

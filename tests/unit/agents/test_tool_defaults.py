from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS
from config.settings import MAIN_AGENT_NAME

_DOMAIN_AGENT_NAMES = frozenset(
    {
        "EmailsAgent",
        "MeetingsAgent",
        "RecordsAgent",
        "ResearchAgent",
        "SlackAgent",
        "SnowflakeAgent",
        "TasksAgent",
    }
)

_WEB_WIKI_TOOL_NAMES = frozenset(
    {
        "delete_wiki",
        "edit_wiki",
        "load_wiki",
        "search_web",
        "write_wiki",
    }
)


def test_domain_agent_defaults_exclude_web_and_wiki_tools_without_changing_other_agent_roles() -> None:
    for agent_name in _DOMAIN_AGENT_NAMES:
        assert SYSTEM_AGENT_TOOL_DEFAULTS[agent_name].isdisjoint(_WEB_WIKI_TOOL_NAMES)

    assert SYSTEM_AGENT_TOOL_DEFAULTS[MAIN_AGENT_NAME] >= _WEB_WIKI_TOOL_NAMES
    assert SYSTEM_AGENT_TOOL_DEFAULTS["DefaultSubAgent"] >= _WEB_WIKI_TOOL_NAMES
    assert "search_web" in SYSTEM_AGENT_TOOL_DEFAULTS["ModelCouncilAgent"]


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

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


def test_list_views_is_scoped_to_records_agent() -> None:
    owners = {agent_name for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "list_views" in tool_names}

    assert owners == {"RecordsAgent"}


def test_create_task_is_scoped_to_tasks_agent() -> None:
    owners = {
        agent_name for agent_name, tool_names in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "create_task" in tool_names
    }

    assert owners == {"TasksAgent"}

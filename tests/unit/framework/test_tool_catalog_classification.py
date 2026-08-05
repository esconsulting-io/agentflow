import pytest

from framework.knowledge.kb_capabilities import KB_CAPABILITY_TOOL_NAMES
from framework.tools.catalog import (
    ARTIFACT_LOADER_TOOL_NAME,
    NEW_AGENT_DEFAULT_TOOL_NAMES,
    PLANNING_TOOL_NAMES,
    RESOURCE_REQUIRED_TOOL_LABELS,
    SKILL_LOADER_TOOL_NAME,
    TOOL_SOURCE_VALUES,
    is_default_for_new_agent,
    validate_tool_source,
)
from tools.automation import AUTOMATION_TOOL_NAMES
from tools.goals import GOAL_STATE_TOOL_NAMES

pytestmark = pytest.mark.unit


def test_resource_required_labels_own_exactly_the_requirement_constants() -> None:
    """The catalog owns one exact name for every resource-required tool."""
    expected_tools = {*KB_CAPABILITY_TOOL_NAMES, SKILL_LOADER_TOOL_NAME, ARTIFACT_LOADER_TOOL_NAME}
    assert set(RESOURCE_REQUIRED_TOOL_LABELS) == expected_tools
    for tool_name in KB_CAPABILITY_TOOL_NAMES:
        assert RESOURCE_REQUIRED_TOOL_LABELS[tool_name] == ("Knowledge bases",)
    assert RESOURCE_REQUIRED_TOOL_LABELS[SKILL_LOADER_TOOL_NAME] == ("Skills",)
    assert RESOURCE_REQUIRED_TOOL_LABELS[ARTIFACT_LOADER_TOOL_NAME] == ("Artifacts",)


def test_tool_source_is_one_exact_four_value_contract() -> None:
    assert {"system", "mcp_server", "toolkit", "custom"} == TOOL_SOURCE_VALUES
    for source in TOOL_SOURCE_VALUES:
        assert validate_tool_source(source) == source

    for invalid in ("default", "mcp", "user", " system ", "", None):
        with pytest.raises(ValueError, match="source must be one of"):
            validate_tool_source(invalid)


def test_new_agent_defaults_are_recommendations_not_a_source() -> None:
    assert {
        "ask_question",
        *AUTOMATION_TOOL_NAMES,
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "get_cached_result",
        "get_current_conversation_link",
        "get_sub_agent_progress",
        *GOAL_STATE_TOOL_NAMES,
        "list_knowledge_bases",
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "message_parent",
        "message_sub_agent",
        "move_wiki",
        *PLANNING_TOOL_NAMES,
        "read_conversation",
        "recall_memory",
        "resolve_users",
        "retrieval",
        "save_memory",
        "search_current_conversation",
        "search_past_conversations",
        "search_web",
        "stop_sub_agent",
        "write_wiki",
    } == NEW_AGENT_DEFAULT_TOOL_NAMES
    assert is_default_for_new_agent("load_skill") is True
    assert is_default_for_new_agent("message_parent") is True
    assert "recommended" not in TOOL_SOURCE_VALUES


def test_bundled_default_extensions_fail_at_registration_for_unknown_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    import agents.tool_defaults as tool_defaults
    import framework.registry as registry

    monkeypatch.setattr(tool_defaults, "SYSTEM_AGENT_TOOL_DEFAULTS", {})
    monkeypatch.setattr(
        registry.tool_registry,
        "get_tool",
        lambda name: types.SimpleNamespace(name="known_tool") if name == "known_tool" else None,
    )

    tool_defaults.extend_system_agent_tool_defaults("DemoAgent", {"known_tool"})
    assert {"DemoAgent": frozenset({"known_tool"})} == tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS

    with pytest.raises(ValueError, match="unknown system agent tool defaults"):
        tool_defaults.extend_system_agent_tool_defaults("DemoAgent", {"missing_tool"})


def test_bundled_default_extension_rejects_empty_iterable(monkeypatch: pytest.MonkeyPatch) -> None:
    import agents.tool_defaults as tool_defaults

    monkeypatch.setattr(tool_defaults, "SYSTEM_AGENT_TOOL_DEFAULTS", {})

    with pytest.raises(ValueError, match="tool_names must not be empty"):
        tool_defaults.extend_system_agent_tool_defaults("DemoAgent", [])


def test_bundled_default_extension_rejects_tool_id_that_is_not_a_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """``get_tool`` also matches by id, so a UUID must not slip into the name manifest."""
    import types

    import agents.tool_defaults as tool_defaults
    import framework.registry as registry

    tool_uuid = "123e4567-e89b-12d3-a456-426614174000"
    registered = types.SimpleNamespace(name="known_tool", id=tool_uuid)

    monkeypatch.setattr(tool_defaults, "SYSTEM_AGENT_TOOL_DEFAULTS", {})
    monkeypatch.setattr(
        registry.tool_registry,
        "get_tool",
        lambda name_or_id: registered if name_or_id in ("known_tool", tool_uuid) else None,
    )

    with pytest.raises(ValueError, match="unknown system agent tool defaults"):
        tool_defaults.extend_system_agent_tool_defaults("DemoAgent", {tool_uuid})
    assert tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS == {}

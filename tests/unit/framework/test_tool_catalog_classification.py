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


def test_artifact_editing_is_recommended_without_becoming_mandatory() -> None:
    from framework.tools.catalog import required_for_resource_labels

    assert is_default_for_new_agent("read_artifact") is True
    assert is_default_for_new_agent("update_artifact") is True
    assert required_for_resource_labels("read_artifact") == ()
    assert required_for_resource_labels("update_artifact") == ()


def test_new_agent_defaults_are_recommendations_not_a_source() -> None:
    assert {
        "ask_question",
        "create_artifact",
        "read_artifact",
        "update_artifact",
        "delete_wiki",
        "edit_wiki",
        "forget_memory",
        "get_cached_result",
        "get_current_conversation_link",
        "get_sub_agent_progress",
        *GOAL_STATE_TOOL_NAMES,
        "load_artifact_spec",
        "load_skill",
        "load_wiki",
        "message_parent",
        "message_sub_agent",
        "move_wiki",
        *PLANNING_TOOL_NAMES,
        "read_conversation",
        "recall_memory",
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


def test_extension_defaults_join_bundled_defaults_without_mutating_them() -> None:
    import agents.tool_defaults as tool_defaults
    from framework.extensions.contributions import extension_contribution_registry

    snapshot = extension_contribution_registry.snapshot()
    try:
        extension_contribution_registry.register_agent_tool_defaults("DemoAgent", {"known_tool"})

        assert tool_defaults.get_system_agent_tool_defaults()["DemoAgent"] == frozenset({"known_tool"})
        assert "DemoAgent" not in tool_defaults.SYSTEM_AGENT_TOOL_DEFAULTS
    finally:
        extension_contribution_registry.restore(snapshot)


def test_extension_tool_recommendations_join_core_catalog_without_mutating_it() -> None:
    from framework.extensions.contributions import extension_contribution_registry

    snapshot = extension_contribution_registry.snapshot()
    try:
        extension_contribution_registry.register_new_agent_tool_recommendations(["customer_lookup"])

        assert is_default_for_new_agent("customer_lookup") is True
        assert "customer_lookup" not in NEW_AGENT_DEFAULT_TOOL_NAMES
    finally:
        extension_contribution_registry.restore(snapshot)


def test_extension_defaults_are_validated_after_agents_and_tools_are_composed() -> None:
    from framework.extensions.contributions import ExtensionContributionError, ExtensionContributionRegistry

    registry = ExtensionContributionRegistry()
    registry.register_agent_tool_defaults("DemoAgent", {"known_tool", "missing_tool"})

    with pytest.raises(ExtensionContributionError, match="unknown_tools_by_agent.*missing_tool"):
        registry.validate_agent_tool_defaults(
            registered_agent_names={"DemoAgent"},
            registered_tool_names={"known_tool"},
        )

    with pytest.raises(ExtensionContributionError, match="unknown_agents.*MissingAgent"):
        registry.register_agent_tool_defaults("MissingAgent", {"known_tool"})
        registry.validate_agent_tool_defaults(
            registered_agent_names={"DemoAgent"},
            registered_tool_names={"known_tool", "missing_tool"},
        )


def test_extension_tool_recommendations_are_validated_after_tools_are_composed() -> None:
    from framework.extensions.contributions import ExtensionContributionError, ExtensionContributionRegistry

    registry = ExtensionContributionRegistry()
    registry.register_new_agent_tool_recommendations(["known_tool", "missing_tool"])

    with pytest.raises(ExtensionContributionError, match="unregistered tools.*missing_tool"):
        registry.validate_new_agent_tool_recommendations(registered_tool_names={"known_tool"})

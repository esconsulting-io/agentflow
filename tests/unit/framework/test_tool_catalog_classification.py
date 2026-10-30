import pytest

from framework.tools.catalog import (
    NEW_AGENT_DEFAULT_TOOL_NAMES,
    TOOL_SOURCE_VALUES,
    is_default_for_new_agent,
    validate_tool_source,
)
from tools.goals import GOAL_STATE_TOOL_NAMES

pytestmark = pytest.mark.unit


def test_tool_source_is_one_exact_four_value_contract() -> None:
    assert {"system", "mcp_server", "toolkit", "custom"} == TOOL_SOURCE_VALUES
    for source in TOOL_SOURCE_VALUES:
        assert validate_tool_source(source) == source

    for invalid in ("default", "mcp", "user", " system ", "", None):
        with pytest.raises(ValueError, match="source must be one of"):
            validate_tool_source(invalid)


def test_new_agent_defaults_leave_requirements_to_agent_configuration() -> None:
    assert is_default_for_new_agent("save_as_file") is True
    assert is_default_for_new_agent("message_parent") is False
    assert is_default_for_new_agent("message_sub_agent") is False
    assert is_default_for_new_agent("get_cached_result") is False
    assert is_default_for_new_agent("planning") is False
    assert is_default_for_new_agent("update_plan") is False
    assert is_default_for_new_agent("retrieval") is False
    assert is_default_for_new_agent("read_kb_document") is False
    assert all(not is_default_for_new_agent(name) for name in GOAL_STATE_TOOL_NAMES)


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

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from framework.agents.tool_executor import ToolExecutor
from framework.context.tool_context import set_auth_principal
from framework.models.enums import ExecutionType
from framework.tools.tool import Tool
from framework.tools.tool_manager import ToolManager

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _scoped_principal(*, resource_type: str, resource_id: str, enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "resource_type": resource_type,
                        "resource_id": resource_id,
                        "strategy": "enablement",
                        "binding_action": "add" if enabled else "remove",
                        "enabled": enabled,
                        "scope_type": "hq",
                        "scope_id": "hq-1",
                        "registered": True,
                    }
                ]
            }
        },
    )


@pytest.mark.parametrize(
    ("resource_type", "role", "resource_id", "name"),
    [
        ("tool", ExecutionType.TOOL, "slack-tool-id", "add_slack_reaction"),
        ("sub_agent", ExecutionType.SUB_AGENT, "member-agent-id", "member_specialist"),
    ],
)
def test_scoped_remove_denies_fabricated_executable_dispatch(
    resource_type: str,
    role: ExecutionType,
    resource_id: str,
    name: str,
) -> None:
    executable = Mock(spec=Tool)
    executable.id = resource_id
    executable.name = name
    executable.role = role
    executable.config = SimpleNamespace(available=True)
    manager = ToolManager("MainAgent")
    manager.register_tool(executable)
    executor = ToolExecutor(
        tool_manager=manager,
        memory_manager=SimpleNamespace(),
        agent_name="MainAgent",
    )

    set_auth_principal(_scoped_principal(resource_type=resource_type, resource_id=resource_id, enabled=False))
    try:
        with pytest.raises(ValueError, match="not available in this execution scope"):
            executor._resolve_tool_call_for_execution(tool_name=name, raw_args="{}")
    finally:
        set_auth_principal(None)

    executable.run.assert_not_called()


def test_scoped_add_preserves_baseline_tool_dispatch() -> None:
    tool = Mock(spec=Tool)
    tool.id = "slack-tool-id"
    tool.name = "add_slack_reaction"
    tool.role = ExecutionType.TOOL
    manager = ToolManager("MainAgent")
    manager.register_tool(tool)
    executor = ToolExecutor(tool_manager=manager, memory_manager=SimpleNamespace(), agent_name="MainAgent")

    set_auth_principal(_scoped_principal(resource_type="tool", resource_id=tool.id, enabled=True))
    try:
        resolved, _signature, _prior = executor._resolve_tool_call_for_execution(tool_name=tool.name, raw_args="{}")
    finally:
        set_auth_principal(None)

    assert resolved is tool


def test_direct_only_tool_cannot_be_dispatched_by_model_executor() -> None:
    tool = Mock(spec=Tool)
    tool.id = "direct-tool-id"
    tool.name = "direct_service_tool"
    tool.role = ExecutionType.TOOL
    tool.runtime_visibility = "direct_only"
    manager = ToolManager("MainAgent")
    manager.register_tool(tool)
    executor = ToolExecutor(tool_manager=manager, memory_manager=SimpleNamespace(), agent_name="MainAgent")

    set_auth_principal(_scoped_principal(resource_type="tool", resource_id=tool.id, enabled=True))
    try:
        with pytest.raises(ValueError, match="only available through direct tool execution"):
            executor._resolve_tool_call_for_execution(tool_name=tool.name, raw_args="{}")
    finally:
        set_auth_principal(None)

    tool.run.assert_not_called()


@pytest.mark.parametrize("dependency_type", ["mcp_server", "integration"])
def test_scoped_dependency_remove_denies_imported_tool_dispatch(dependency_type: str) -> None:
    tool = Mock(spec=Tool)
    tool.id = "imported-tool-id"
    tool.name = "imported_action"
    tool.role = ExecutionType.TOOL
    tool.mcp_config = SimpleNamespace(server_id="server-123") if dependency_type == "mcp_server" else None
    tool.integration_dependencies = (SimpleNamespace(integration_id="crm"),) if dependency_type == "integration" else ()
    manager = ToolManager("MainAgent")
    manager.register_tool(tool)
    executor = ToolExecutor(tool_manager=manager, memory_manager=SimpleNamespace(), agent_name="MainAgent")
    dependency_id = "server-123" if dependency_type == "mcp_server" else "crm"

    set_auth_principal(_scoped_principal(resource_type=dependency_type, resource_id=dependency_id, enabled=False))
    try:
        with pytest.raises(ValueError, match="not available in this execution scope"):
            executor._resolve_tool_call_for_execution(tool_name=tool.name, raw_args="{}")
    finally:
        set_auth_principal(None)

    tool.run.assert_not_called()


def test_installation_policy_denies_dispatch_even_when_scope_and_assignment_allow_it():
    from framework.exceptions import ToolExecutionError
    from framework.extensions import register_tool_runtime_policy
    from framework.extensions.contributions import extension_contribution_registry

    tool = Tool(name="restricted_action", description="fixture", func=lambda: "unexpected")
    manager = ToolManager("MainAgent")
    manager.register_tool(tool)
    executor = ToolExecutor(tool_manager=manager, memory_manager=SimpleNamespace(), agent_name="MainAgent")
    snapshot = extension_contribution_registry.snapshot()
    set_auth_principal(_scoped_principal(resource_type="tool", resource_id=tool.id, enabled=True))
    try:
        assert executor._resolve_tool_call_for_execution(tool_name=tool.name, raw_args="{}")[0] is tool
        register_tool_runtime_policy("test.runtime", disabled_tools={tool.name})
        with pytest.raises(ToolExecutionError) as caught:
            executor._resolve_tool_call_for_execution(tool_name=tool.name, raw_args="{}")
        assert caught.value.error_type == "TOOL_DISABLED_BY_POLICY"
        assert caught.value.is_retryable is False
    finally:
        extension_contribution_registry.restore(snapshot)
        set_auth_principal(None)

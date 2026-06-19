import sys

import pytest

from framework.registry import tool_registry
from framework.toolkits.discovery import import_toolkit_modules
from framework.tools.discovery import ToolDiscoveryError, import_internal_capability_modules, import_tool_modules

pytestmark = pytest.mark.unit


def _remove_modules(module_prefix: str) -> None:
    for name in list(sys.modules):
        if name == module_prefix or name.startswith(f"{module_prefix}."):
            sys.modules.pop(name, None)


def _snapshot_tool_registry(tool_registry):
    with tool_registry._lock:
        global_state = {
            "tools_by_name": dict(tool_registry._tools_by_name),
            "tools_by_id": dict(tool_registry._tools_by_id),
            "tool_target_agents": {
                tool_name: set(agent_names) for tool_name, agent_names in tool_registry._tool_target_agents.items()
            },
            "sub_agent_evictability": dict(tool_registry._sub_agent_evictability),
        }
    with tool_registry._tenant_lock:
        tenant_states = dict(tool_registry._tenant_states)

    return global_state, tenant_states


def _restore_tool_registry(tool_registry, snapshot) -> None:
    global_state, tenant_states = snapshot

    with tool_registry._lock:
        tool_registry._tools_by_name.clear()
        tool_registry._tools_by_name.update(global_state["tools_by_name"])
        tool_registry._tools_by_id.clear()
        tool_registry._tools_by_id.update(global_state["tools_by_id"])
        tool_registry._tool_target_agents.clear()
        tool_registry._tool_target_agents.update(global_state["tool_target_agents"])
        tool_registry._sub_agent_evictability.clear()
        tool_registry._sub_agent_evictability.update(global_state["sub_agent_evictability"])

    with tool_registry._tenant_lock:
        tool_registry._tenant_states.clear()
        tool_registry._tenant_states.update(tenant_states)


def _assert_tool_registry_matches_snapshot(tool_registry, snapshot) -> None:
    global_state, tenant_states = snapshot

    with tool_registry._lock:
        assert tool_registry._tools_by_name == global_state["tools_by_name"]
        assert tool_registry._tools_by_id == global_state["tools_by_id"]
        assert tool_registry._tool_target_agents == global_state["tool_target_agents"]
        assert tool_registry._sub_agent_evictability == global_state["sub_agent_evictability"]

    with tool_registry._tenant_lock:
        assert tool_registry._tenant_states == tenant_states


def test_import_tool_modules_recurses_into_nested_packages(tmp_path, monkeypatch):
    package_root = tmp_path / "sample_tools"
    nested = package_root / "alpha" / "beta"
    nested.mkdir(parents=True)
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "alpha" / "__init__.py").write_text("", encoding="utf-8")
    (nested / "__init__.py").write_text("", encoding="utf-8")
    (nested / "deep_tool.py").write_text("VALUE = 1\n", encoding="utf-8")
    (nested / "_private_tool.py").write_text("VALUE = 2\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))

    result = import_tool_modules("sample_tools")

    assert "sample_tools.alpha.beta.deep_tool" in result.loaded_modules
    assert "sample_tools.alpha.beta._private_tool" not in result.loaded_modules
    assert result.failed_modules == {}

    _remove_modules("sample_tools")


def test_import_tool_modules_can_report_or_raise_import_failures(tmp_path, monkeypatch):
    package_root = tmp_path / "broken_tools"
    package_root.mkdir()
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))

    result = import_tool_modules("broken_tools", raise_on_failure=False)
    assert result.failed_modules == {"broken_tools.broken": "RuntimeError: boom"}

    with pytest.raises(ToolDiscoveryError, match="broken_tools.broken"):
        import_tool_modules("broken_tools")

    _remove_modules("broken_tools")


def test_import_toolkit_modules_recurses_into_toolkit_packages(tmp_path, monkeypatch):
    package_root = tmp_path / "sample_toolkits"
    toolkit = package_root / "example"
    toolkit.mkdir(parents=True)
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (toolkit / "__init__.py").write_text("", encoding="utf-8")
    (toolkit / "TOOLKIT.py").write_text("VALUE = 1\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))

    result = import_toolkit_modules("sample_toolkits")

    assert "sample_toolkits.example.TOOLKIT" in result.loaded_modules
    assert result.failed_modules == {}

    _remove_modules("sample_toolkits")


@pytest.mark.asyncio
async def test_syncly_toolkit_registers_main_agent_tool(isolated_service_registry):  # noqa: ARG001
    from framework.agents.agent import Agent
    from framework.models.executable import EventType
    from framework.registry import tool_registry

    registry_snapshot = _snapshot_tool_registry(tool_registry)

    _remove_modules("toolkits")
    tool_registry.clear()

    try:
        result = import_toolkit_modules()

        assert "toolkits.syncly.TOOLKIT" in result.loaded_modules
        assert tool_registry.get_tool("syncly_toolkit_ping") is not None

        assert "toolkits.syncly.TOOLKIT" in sys.modules
        toolkit_module = sys.modules["toolkits.syncly.TOOLKIT"]
        assert hasattr(toolkit_module, "TOOLKIT_MANIFEST")
        manifest = toolkit_module.TOOLKIT_MANIFEST
        assert manifest["mode"] == "local"
        assert "endpoint" not in manifest
        assert manifest["tools"][0]["name"] == "syncly_toolkit_ping"
        assert manifest["tools"][0]["auth_mode"] == "current"
        assert manifest["tools"][0]["visible_to"] == {"agents": ["MainAgent"]}
        assert manifest["tools"][0]["input_schema"]["properties"]["message"]["type"] == "string"

        main_agent = Agent(name="MainAgent")
        assert "syncly_toolkit_ping" in main_agent.list_tools()

        other_agent = Agent(name="OtherAgent")
        assert "syncly_toolkit_ping" not in other_agent.list_tools()

        toolkit_tool = main_agent.tool_manager.get_tool("syncly_toolkit_ping")
        events = [
            event
            async for event in toolkit_tool.run(
                input={"message": "hello from syncly toolkit", "uppercase": True},
                stream=False,
                verbose=False,
            )
        ]
        assert not any(event.type == EventType.ERROR for event in events)
        assert any(
            event.type == EventType.END
            and isinstance(event.content, dict)
            and event.content.get("result", {}).get("message") == "HELLO FROM SYNCLY TOOLKIT"
            for event in events
        )
    finally:
        _restore_tool_registry(tool_registry, registry_snapshot)
        _assert_tool_registry_matches_snapshot(tool_registry, registry_snapshot)
        _remove_modules("toolkits")


def test_import_internal_capability_modules_loads_goal_progress_tool():
    result = import_internal_capability_modules()

    assert "tools.internal.goal_progress" in result.loaded_modules
    goal_progress_tool = tool_registry.get_tool("update_goal_progress")
    assert goal_progress_tool is not None
    assert goal_progress_tool.show_in_timeline is False
    assert goal_progress_tool.show_in_panel is False
    assert "update_goal_progress" in [tool.name for tool in tool_registry.get_tools_for_agent("MainAgent")]
    assert "update_goal_progress" not in [tool.name for tool in tool_registry.get_tools_for_agent("OtherAgent")]

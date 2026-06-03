from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from fastapi import HTTPException
import pytest

from app.endpoints import management
from app.endpoints.shared import ToolDryRunRequest
from framework.models.enums import ExecutionType
from framework.services.tool_service import ToolData, ToolService
from framework.tools import tool as tool_module

pytestmark = pytest.mark.unit


def _runtime_tool(name: str, **overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": name,
        "name": name,
        "label": None,
        "description": f"{name} tool.",
        "input_schema_openai": {"type": "object", "properties": {}},
        "group": None,
        "icon": None,
        "icon_variant": None,
        "icon_color": None,
        "animation_type": None,
        "source_type": None,
        "show_in_timeline": True,
        "show_in_panel": False,
        "client_dependencies": [],
        "version": 1,
        "updated_at": None,
        "auth": None,
        "supports_async": True,
        "credentials": None,
        "role": ExecutionType.TOOL,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.mark.asyncio
async def test_list_tools_uses_batch_persisted_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_tool = _runtime_tool(
        "customer_echo",
        id="persisted-tool",
        description="Echo a value.",
        version=2,
    )

    class FakeToolManager:
        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

        @staticmethod
        def list_tools(format: str):
            assert format == "objects"
            return [runtime_tool]

    agent = SimpleNamespace(name="MainAgent", tool_manager=FakeToolManager())
    batch_calls: list[tuple[set[str], set[str]]] = []

    async def fake_get_agent_by_id(_agent_id: str):
        return agent

    async def fake_get_tools_by_ids_or_names(tool_ids: set[str], names: set[str]):
        batch_calls.append((tool_ids, names))
        return [
            ToolData(
                id="persisted-tool",
                name="customer_echo",
                description="Echo a value.",
                function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
                is_system_tool=False,
                tool_type="customer_toolkit",
                metadata={"origin": "customer_toolkit", "toolkit_id": "acme_tools", "toolkit_version": "1.0.0"},
            )
        ]

    async def fail_single_tool_lookup(*_args, **_kwargs):
        raise AssertionError("list endpoint should not issue per-tool persisted lookups")

    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(ToolService, "get_tools_by_ids_or_names", fake_get_tools_by_ids_or_names)
    monkeypatch.setattr(ToolService, "get_tool", fail_single_tool_lookup)
    monkeypatch.setattr(ToolService, "get_tool_by_name", fail_single_tool_lookup)

    result = await management.list_tools(id="MainAgent", current_user=SimpleNamespace())

    assert batch_calls == [({"persisted-tool"}, {"customer_echo"})]
    assert len(result) == 1
    assert result[0].origin == "customer_toolkit"
    assert result[0].toolkit_id == "acme_tools"


@pytest.mark.asyncio
async def test_get_tool_info_returns_resolved_agent_db_id(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_tool = _runtime_tool("customer_echo", id="persisted-tool")

    class FakeToolManager:
        @staticmethod
        def get_tool_by_id(tool_id: str):
            return runtime_tool if tool_id == "persisted-tool" else None

        @staticmethod
        def get_tool(name: str):
            return runtime_tool if name == "customer_echo" else None

        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

    agent = SimpleNamespace(name="MainAgent", _db_agent_id="agent-main-db-id", tool_manager=FakeToolManager())

    async def fake_get_agent_by_id(_agent_id: str):
        return agent

    async def fake_get_persisted_tool_lookup(_tools):
        return {"by_id": {}, "by_name": {}}

    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "_get_persisted_tool_lookup", fake_get_persisted_tool_lookup)

    result = await management.get_tool_info(id="MainAgent", tool_identifier="customer_echo")

    assert result.agent_id == "agent-main-db-id"


@pytest.mark.asyncio
async def test_list_tools_include_disabled_returns_inactive_assignment_with_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    active_tool = _runtime_tool(
        "active_tool",
        id="active-tool",
        description="Active tool.",
    )
    disabled_tool = _runtime_tool(
        "disabled_tool",
        id="disabled-tool",
        description="Disabled tool.",
    )

    class FakeToolManager:
        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

        @staticmethod
        def list_tools(format: str):
            assert format == "objects"
            return [active_tool]

    class FakeRows:
        def fetchall(self):
            return [
                SimpleNamespace(
                    tool_name="active_tool",
                    is_active=True,
                    config={"require_approval": False},
                    is_system_tool=True,
                    agent_is_system_agent=True,
                ),
                SimpleNamespace(
                    tool_name="disabled_tool",
                    is_active=False,
                    config={"require_approval": True},
                    is_system_tool=True,
                    agent_is_system_agent=True,
                ),
            ]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, statement, *_args, **_kwargs):
            assert "JOIN agents a ON a.id = at.agent_id" in str(statement)
            return FakeRows()

    class FakeDB:
        def async_session_factory(self):
            return FakeSession()

    class FakeRegistry:
        @staticmethod
        def get_tool(name: str):
            return disabled_tool if name == "disabled_tool" else None

        @staticmethod
        def get_decorator_tool_target_agents(_name: str):
            return {"MainAgent"}

    agent = SimpleNamespace(name="MainAgent", tool_manager=FakeToolManager())

    async def fake_get_agent_by_id(_agent_id: str):
        return agent

    async def fake_get_database():
        return FakeDB()

    async def fake_get_tools_by_ids_or_names(tool_ids: set[str], names: set[str]):  # noqa: ARG001
        return []

    async def fake_require_admin(_current_user):
        return None

    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "tool_registry", FakeRegistry())
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(ToolService, "get_tools_by_ids_or_names", fake_get_tools_by_ids_or_names)

    result = await management.list_tools(id="MainAgent", include_disabled=True, current_user=SimpleNamespace())

    by_name = {tool.name: tool for tool in result}
    assert by_name["active_tool"].enabled is True
    assert by_name["active_tool"].requires_approval is False
    assert by_name["disabled_tool"].enabled is False
    assert by_name["disabled_tool"].requires_approval is True


@pytest.mark.asyncio
async def test_get_agent_tool_assignments_keeps_user_agent_system_tool_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRows:
        def fetchall(self):
            return [
                SimpleNamespace(
                    tool_name="parent_tool",
                    is_active=False,
                    config={},
                    is_system_tool=True,
                    agent_is_system_agent=False,
                )
            ]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, *_args, **_kwargs):
            return FakeRows()

    class FakeDB:
        def async_session_factory(self):
            return FakeSession()

    class FakeRegistry:
        @staticmethod
        def get_decorator_tool_target_agents(_name: str):
            return {"MainAgent"}

    async def fake_get_database():
        return FakeDB()

    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "tool_registry", FakeRegistry())

    result = await management._get_agent_tool_assignments("user-sub-agent", "CustomerSubAgent")

    assert result == {"parent_tool": management.ToolAssignmentState(enabled=False, config={})}


@pytest.mark.asyncio
async def test_update_tool_enabled_allows_capability_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    capability_tool = _runtime_tool(
        "planning",
        description="Plan work.",
        group="Capability",
    )

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return capability_tool

        @staticmethod
        def remove_tool(_name: str):
            raise AssertionError("enabling should not remove the tool")

        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

    class FakeAgent:
        name = "MainAgent"
        tool_manager = FakeToolManager()

        @staticmethod
        def register_tool(_tool):
            return None

    class FakeDB:
        def __init__(self) -> None:
            self.assigned: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assigned.append((agent_id, tool_name))
            return True

    fake_db = FakeDB()

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return fake_db

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return capability_tool

    async def fake_get_agent_tool_assignments(_agent_id: str, _agent_name: str):
        return {"planning": management.ToolAssignmentState(enabled=True, config={})}

    async def fake_get_persisted_tool_lookup(_tools):
        return {"by_id": {}, "by_name": {}}

    class FakeRegistry:
        @staticmethod
        async def invalidate_cache(_agent_id: str):
            return None

    class FakeToolRegistry:
        @staticmethod
        def is_capability_tool(_tool_name: str):
            return True

        @staticmethod
        def invalidate_tenant_state():
            return None

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "require_tool_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)
    monkeypatch.setattr(management, "_get_persisted_tool_lookup", fake_get_persisted_tool_lookup)
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeRegistry())
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())

    result = await management.update_tool_enabled(
        management.ToolEnabledUpdate(enabled=True),
        id="agent-main",
        tool_identifier="planning",
        current_user=SimpleNamespace(),
    )

    assert fake_db.assigned == [("agent-main", "planning")]
    assert result.name == "planning"
    assert result.enabled is True


@pytest.mark.asyncio
async def test_update_tool_enabled_rejects_unassigned_registry_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    registry_tool = _runtime_tool("search_web", description="Search the web.")

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return None

    class FakeAgent:
        name = "UnrelatedAgent"
        tool_manager = FakeToolManager()

    class FakeDB:
        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str) -> bool:
            raise AssertionError("unassigned registry tools must not be assigned through the enablement endpoint")

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return FakeDB()

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return registry_tool

    async def fake_get_agent_tool_assignments(_agent_id: str, _agent_name: str):
        return {}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "require_tool_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_enabled(
            management.ToolEnabledUpdate(enabled=True),
            id="agent-unrelated",
            tool_identifier="search_web",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 404
    assert "Tool assignment 'search_web' not found" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_tool_enabled_rejects_sub_agent_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    sub_agent_entry = _runtime_tool("ResearchAgent", role=ExecutionType.SUB_AGENT)

    class FakeAgent:
        name = "MainAgent"

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        raise AssertionError("sub-agent entries must not touch agent_tools")

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return sub_agent_entry

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "require_tool_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_enabled(
            management.ToolEnabledUpdate(enabled=False),
            id="agent-main",
            tool_identifier="ResearchAgent",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Tool 'ResearchAgent' not found"


@pytest.mark.asyncio
async def test_update_tool_approval_rejects_unassigned_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_tool = _runtime_tool("search_web", description="Search the web.")

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return None

    class FakeAgent:
        name = "UnrelatedAgent"
        tool_manager = FakeToolManager()

    class FakeDB:
        async def update_agent_tool_config(self, _agent_id: str, _tool_name: str, _config: dict[str, Any]) -> bool:
            raise AssertionError("approval updates must not create or mutate unassigned tool rows")

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return FakeDB()

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return runtime_tool

    async def fake_get_agent_tool_assignments(_agent_id: str, _agent_name: str):
        return {}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "require_tool_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_approval(
            id="agent-unrelated",
            tool_identifier="search_web",
            update=management.ToolApprovalUpdate(enabled=True),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 404
    assert "Tool assignment 'search_web' not found" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_dry_run_validates_args_schema_before_sandbox_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    class FakeSecureExecutor:
        def __init__(self, timeout: float = 10.0, *, mode: str = "auto") -> None:  # noqa: ARG002
            pass

        def execute_securely(self, *_args, **_kwargs):
            raise AssertionError("dry-run must not execute invalid arguments")

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "require_tool_scope", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_module, "SecureExecutor", FakeSecureExecutor)

    with pytest.raises(HTTPException) as exc_info:
        await management.dry_run_tool(
            ToolDryRunRequest(
                function_code="def _dry_run_tool(value: str) -> dict:\n    return {'value': value}\n",
                args_schema={
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                    "required": ["value"],
                },
                arguments={},
            ),
            id="agent-main",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == 422
    assert exc_info.value.detail["message"].startswith("Parameter validation failed for tool '_dry_run_tool'")
    assert "Missing required parameter 'value'" in exc_info.value.detail["message"]

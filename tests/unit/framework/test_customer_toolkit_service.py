from __future__ import annotations

from typing import Any

import pytest

from framework.integrations.tool_dependencies import (
    clear_customer_tool_integration_dependencies,
    get_tool_integration_dependencies,
)
from framework.services import customer_toolkit_service as module
from framework.services.tool_service import ToolData, tool_runtime_from_data
from framework.tools.sandbox.deno_argv import deno_executable_ready

pytestmark = pytest.mark.unit

requires_deno = pytest.mark.skipif(
    not deno_executable_ready(),
    reason="Deno executable not installed; sandbox tool discovery requires the bundled Deno binary.",
)

_SAMPLE_SOURCE = """
/**
 * @tool
 * @name customer_echo
 * @description Echo a value.
 * @param value - Input value
 * @allowNet {string[]} ["api.example.com"]
 * @integrationDependencies.perplexity required
 */
export async function customer_echo(value) {
  return { value };
}
"""


class _NoopAsyncTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False


class _NoopAsyncSession:
    def begin(self):
        return _NoopAsyncTransaction()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, *_args, **_kwargs):
        return None


class _ToolkitDbSessionMixin:
    def async_session_factory(self):
        return _NoopAsyncSession()


class _SingleValueResult:
    def __init__(self, value: str | None) -> None:
        self.value = value

    def fetchone(self):
        return None if self.value is None else type("Row", (), {"id": self.value})()

    def scalar_one_or_none(self) -> str | None:
        return self.value


@pytest.fixture(autouse=True)
def _clear_customer_tool_deps() -> None:
    clear_customer_tool_integration_dependencies()


@requires_deno
def test_preview_customer_toolkit_source_accepts_jsdoc_module() -> None:
    preview = module.preview_customer_toolkit_source(_SAMPLE_SOURCE, module_name="acme-tools")

    assert preview["valid"] is True
    assert preview["module_name"] == "acme-tools"
    assert preview["tools"][0]["name"] == "customer_echo"
    assert preview["tools"][0]["network_allowlist"] == ["api.example.com"]


@pytest.mark.asyncio
async def test_resolve_target_agent_ids_rejects_inactive_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    executed_sql: list[str] = []

    class _InactiveAgentSession(_NoopAsyncSession):
        async def execute(self, statement, *_args, **_kwargs):
            executed_sql.append(str(statement))
            return _SingleValueResult(None)

    class _InactiveAgentDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _InactiveAgentSession()

    async def fake_get_database():
        return _InactiveAgentDb()

    monkeypatch.setattr(module, "get_database", fake_get_database)

    with pytest.raises(module.CustomerToolkitError, match="Active agent 'disabled-agent' not found"):
        await module._resolve_target_agent_ids(["disabled-agent"])

    assert "AND is_active = true" in executed_sql[0]


@pytest.mark.asyncio
async def test_assign_tool_to_agents_rechecks_active_agent_in_write_transaction() -> None:
    executed_sql: list[str] = []

    class _InactiveAgentSession(_NoopAsyncSession):
        async def execute(self, statement, *_args, **_kwargs):
            executed_sql.append(str(statement))
            return _SingleValueResult(None)

    with pytest.raises(module.CustomerToolkitError, match="Active agent 'disabled-agent' not found"):
        await module._assign_tool_to_agents(
            ["disabled-agent"],
            "11111111-1111-1111-1111-111111111111",
            session=_InactiveAgentSession(),
        )

    assignment_sql = next(sql for sql in executed_sql if "INSERT INTO agent_tools" in sql)
    assert "a.is_active = true" in assignment_sql
    assert "RETURNING tool_id" in assignment_sql
    assert any("pg_advisory_xact_lock" in sql for sql in executed_sql)


@pytest.mark.asyncio
async def test_list_customer_toolkits_groups_by_module_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_list_tools(*, include_system: bool, limit: int, offset: int) -> list[ToolData]:
        assert include_system is False
        if offset == 0:
            return [
                ToolData(
                    id="toolkit-tool",
                    name="customer_echo",
                    description="Echo",
                    function_code="",
                    tool_type="customer_toolkit",
                    metadata={
                        "origin": "customer_toolkit",
                        "module_name": "acme-tools",
                        "module_sha256": "abc123",
                        "module_s3_key": "toolkits/modules/acme-tools/abc123/module.ts",
                        "export_name": "customer_echo",
                        "version": 3,
                    },
                )
            ]
        return []

    monkeypatch.setattr(module.ToolService, "list_tools", fake_list_tools)

    result = await module.list_customer_toolkits()

    assert result == [
        {
            "module_name": "acme-tools",
            "sha256": "abc123",
            "s3_key": "toolkits/modules/acme-tools/abc123/module.ts",
            "tools": [
                {
                    "name": "customer_echo",
                    "id": "toolkit-tool",
                    "export_name": "customer_echo",
                    "revision": 3,
                }
            ],
        }
    ]


@pytest.mark.asyncio
@requires_deno
async def test_import_customer_toolkit_persists_deno_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    created_kwargs: dict[str, Any] = {}
    archived: dict[str, Any] = {}

    async def fake_archive(**kwargs):
        archived.update(kwargs)
        return "toolkits/modules/acme-tools/deadbeef/module.ts"

    async def fake_resolve_target_agent_ids(_target_agent_ids):
        return ["MainAgent"]

    async def fake_create_tool(**kwargs):
        created_kwargs.update(kwargs)
        return ToolData(
            id="tool-1",
            name=kwargs["name"],
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            tool_type=kwargs.get("tool_type"),
            configuration={
                "sandbox_mode": kwargs.get("sandbox_mode"),
                "export_name": kwargs.get("export_name"),
                "integration_dependencies": kwargs.get("integration_dependencies"),
                "network_allowlist": kwargs.get("network_allowlist"),
            },
            metadata=kwargs.get("metadata"),
        )

    monkeypatch.setattr(module, "_archive_module_source", fake_archive)
    monkeypatch.setattr(module, "_resolve_target_agent_ids", fake_resolve_target_agent_ids)

    async def fake_load_existing(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(module, "_load_existing_module_tools", fake_load_existing)

    async def fake_lock(*_args, **_kwargs):
        return None

    monkeypatch.setattr(module, "_lock_tool_names_for_import", fake_lock)

    async def fake_assign(*_args, **_kwargs):
        return ["MainAgent"]

    monkeypatch.setattr(module, "_assign_tool_to_agents", fake_assign)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    async def fake_get_database():
        return _ToolkitDbSessionMixin()

    monkeypatch.setattr(module, "get_database", fake_get_database)

    result = await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="user-1",
        source=_SAMPLE_SOURCE,
        module_name="acme-tools",
    )

    assert archived["module_name"] == "acme-tools"
    assert created_kwargs["sandbox_mode"] == "deno"
    assert created_kwargs["function_code"] == ""
    assert created_kwargs["export_name"] == "customer_echo"
    assert created_kwargs["network_allowlist"] == ["api.example.com"]
    assert created_kwargs["integration_dependencies"] == [
        {"integration_id": "perplexity", "mode": "required"},
    ]
    assert get_tool_integration_dependencies("customer_echo")[0].integration_id == "perplexity"
    assert result.tools[0].export_name == "customer_echo"


def test_tool_runtime_from_data_registers_customer_integration_dependencies() -> None:
    tool = tool_runtime_from_data(
        ToolData(
            id="tool-1",
            name="customer_echo",
            description="Echo",
            function_code="",
            tool_type="customer_toolkit",
            configuration={
                "sandbox_mode": "deno",
                "export_name": "customer_echo",
                "integration_dependencies": [{"integration_id": "perplexity", "mode": "required"}],
                "network_allowlist": ["api.example.com"],
            },
            metadata={"origin": "customer_toolkit", "module_name": "acme-tools"},
        )
    )

    assert tool.sandbox_mode == "deno"
    assert tool.runtime_configuration["export_name"] == "customer_echo"
    assert get_tool_integration_dependencies("customer_echo")[0].integration_id == "perplexity"


@pytest.mark.asyncio
@requires_deno
async def test_import_customer_toolkit_revives_uninstalled_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    inactive_tool = ToolData(
        id="tool-1",
        name="customer_echo",
        description="Old echo",
        function_code="",
        tool_type="customer_toolkit",
        is_active=False,
        metadata={
            "origin": "customer_toolkit",
            "module_name": "acme-tools",
            "inactive_reason": "deleted",
            "version": 2,
        },
    )
    update_called = False
    reactivate_called = False

    async def fake_archive(**_kwargs):
        return "toolkits/modules/acme-tools/deadbeef/module.ts"

    async def fake_resolve_target_agent_ids(_target_agent_ids):
        return ["MainAgent"]

    async def fake_load_existing(_session, module_name):
        assert module_name == "acme-tools"
        return {inactive_tool.name: inactive_tool}

    async def fake_update_tool(tool_id, **kwargs):
        nonlocal update_called
        update_called = True
        assert tool_id == "tool-1"
        assert kwargs["description"] == "Echo a value."
        return ToolData(
            id="tool-1",
            name="customer_echo",
            description=kwargs["description"],
            function_code="",
            tool_type="customer_toolkit",
            is_active=False,
            metadata={"origin": "customer_toolkit", "module_name": "acme-tools", "version": 3},
            configuration=kwargs.get("configuration_patch"),
        )

    async def fake_get_tool(tool_id, *, session=None):
        assert tool_id == "tool-1"
        return ToolData(
            id="tool-1",
            name="customer_echo",
            description="Echo a value.",
            function_code="",
            tool_type="customer_toolkit",
            is_active=True,
            metadata={"origin": "customer_toolkit", "module_name": "acme-tools", "version": 3},
        )

    async def fake_reactivate_tool(_session, tool_id, agent_ids):
        nonlocal reactivate_called
        reactivate_called = True
        assert tool_id == "tool-1"
        assert agent_ids == ["MainAgent"]

    async def fake_create_tool(**_kwargs):
        raise AssertionError("create_tool should not run when an uninstalled tool row already exists")

    monkeypatch.setattr(module, "_archive_module_source", fake_archive)
    monkeypatch.setattr(module, "_resolve_target_agent_ids", fake_resolve_target_agent_ids)
    monkeypatch.setattr(module, "_load_existing_module_tools", fake_load_existing)

    async def fake_lock(*_args, **_kwargs):
        return None

    monkeypatch.setattr(module, "_lock_tool_names_for_import", fake_lock)

    async def fake_assign(*_args, **_kwargs):
        return ["MainAgent"]

    monkeypatch.setattr(module, "_assign_tool_to_agents", fake_assign)
    monkeypatch.setattr(module, "_reactivate_tool", fake_reactivate_tool)
    monkeypatch.setattr(module.ToolService, "update_tool", fake_update_tool)
    monkeypatch.setattr(module.ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    async def fake_get_database():
        return _ToolkitDbSessionMixin()

    monkeypatch.setattr(module, "get_database", fake_get_database)

    result = await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="user-1",
        source=_SAMPLE_SOURCE,
        module_name="acme-tools",
    )

    assert update_called is True
    assert reactivate_called is True
    assert result.tools[0].status == "updated"
    assert result.tools[0].name == "customer_echo"


@pytest.mark.asyncio
async def test_uninstall_customer_toolkit_marks_tools_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = ToolData(
        id="tool-1",
        name="customer_echo",
        description="Echo",
        function_code="",
        tool_type="customer_toolkit",
        metadata={"origin": "customer_toolkit", "module_name": "acme-tools"},
    )
    executed: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_NoopAsyncSession):
        async def execute(self, statement, params=None, **_kwargs):
            executed.append((str(statement), params or {}))
            return None

    class _RecordingDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _RecordingSession()

    async def fake_load_module_tools(module_name, *, session=None):
        assert module_name == "acme-tools"
        return [tool]

    monkeypatch.setattr(module, "_load_module_tools", fake_load_module_tools)

    async def fake_get_database():
        return _RecordingDb()

    monkeypatch.setattr(module, "get_database", fake_get_database)

    result = await module.uninstall_customer_toolkit("acme-tools")

    assert result.module_name == "acme-tools"
    assert result.removed_tools == ["customer_echo"]
    assert any(
        params.get("inactive_reason") == "deleted" for statement, params in executed if "inactive_reason" in statement
    )
    assignment_update_sql = next(statement for statement, _params in executed if "UPDATE agent_tools" in statement)
    assert "assignment_source" not in assignment_update_sql
    assert get_tool_integration_dependencies("customer_echo") == ()


@pytest.mark.asyncio
async def test_reactivate_tool_scopes_agent_assignments_to_target_agents() -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_NoopAsyncSession):
        async def execute(self, statement, params=None, **_kwargs):
            executed.append((str(statement), params or {}))
            return None

    await module._reactivate_tool(
        _RecordingSession(),
        "tool-1",
        ["agent-a", "agent-b"],
    )

    agent_tool_updates = [
        (statement, params)
        for statement, params in executed
        if "UPDATE agent_tools" in statement and params.get("tool_id") == "tool-1"
    ]
    assert len(agent_tool_updates) == 1
    _, params = agent_tool_updates[0]
    assert params["agent_ids"] == ["agent-a", "agent-b"]
    assert "agent_id = ANY(:agent_ids)" in agent_tool_updates[0][0]
    assert "assignment_source" not in agent_tool_updates[0][0]
    assert sum("pg_advisory_xact_lock" in statement for statement, _params in executed) == 2

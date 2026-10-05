from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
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


class _NoopResult:
    def first(self):
        return None

    def fetchall(self):
        return []


class _NoopAsyncSession:
    def begin(self):
        return _NoopAsyncTransaction()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def execute(self, *_args, **_kwargs):
        return _NoopResult()


class _ToolkitDbSessionMixin:
    def async_session_factory(self):
        return _NoopAsyncSession()

    async def assign_tool_to_agent(self, agent_id, tool_id, *, session):
        assert agent_id == "agent-1"
        assert tool_id == "tool-1"
        assert isinstance(session, _NoopAsyncSession)
        return True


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


def test_toolkit_preview_rejects_policy_hidden_generated_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "_parse_module_source", lambda *_args, **_kwargs: [SimpleNamespace(name="hidden_tool")])
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={"hidden_tool"})

        with pytest.raises(module.CustomerToolkitError, match="unavailable"):
            module.preview_customer_toolkit_source("export function hidden_tool() {}", module_name="hidden-tools")
    finally:
        extension_contribution_registry.restore(snapshot)


@pytest.mark.asyncio
async def test_toolkit_import_rejects_policy_hidden_name_before_archiving_or_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(module, "_parse_module_source", lambda *_args, **_kwargs: [SimpleNamespace(name="hidden_tool")])
    archive = AsyncMock()
    monkeypatch.setattr(module, "_archive_module_source", archive)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={"hidden_tool"})

        with pytest.raises(module.CustomerToolkitError, match="unavailable"):
            await module.import_customer_toolkit(
                tenant_id="tenant-a",
                user_id="user-a",
                agent_id="agent-a",
                source="export function hidden_tool() {}",
                module_name="hidden-tools",
            )
    finally:
        extension_contribution_registry.restore(snapshot)

    archive.assert_not_awaited()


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
                    source="toolkit",
                    metadata={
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
async def test_toolkit_catalog_hides_entire_module_when_one_module_tool_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _tool(name: str, module_name: str) -> ToolData:
        return ToolData(
            id=f"id-{name}",
            name=name,
            description=name,
            function_code="",
            source="toolkit",
            metadata={
                "module_name": module_name,
                "module_sha256": f"sha-{module_name}",
                "module_s3_key": f"toolkits/{module_name}.ts",
                "export_name": name,
            },
        )

    async def fake_list_tools(*, include_system: bool, limit: int, offset: int) -> list[ToolData]:
        return [
            _tool("visible_tool", "mixed-tools"),
            _tool("hidden_tool", "mixed-tools"),
            _tool("safe_tool", "safe-tools"),
        ]

    monkeypatch.setattr(module.ToolService, "list_tools", fake_list_tools)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={"hidden_tool"})

        result = await module.list_customer_toolkits()
    finally:
        extension_contribution_registry.restore(snapshot)

    assert [entry["module_name"] for entry in result] == ["safe-tools"]


@pytest.mark.asyncio
@requires_deno
@pytest.mark.parametrize("assign_to_agent", [True, False])
async def test_import_customer_toolkit_persists_deno_tools(
    monkeypatch: pytest.MonkeyPatch, assign_to_agent: bool
) -> None:
    created_kwargs: dict[str, Any] = {}
    archived: dict[str, Any] = {}
    registrations: list[tuple[str, list[dict[str, str]]]] = []
    assignments: list[tuple[str, str]] = []

    class _CommitCheckingTransaction(_NoopAsyncTransaction):
        async def __aexit__(self, exc_type, exc, traceback):
            assert registrations == []
            return False

    class _CommitCheckingSession(_NoopAsyncSession):
        def begin(self):
            return _CommitCheckingTransaction()

    class _CommitCheckingDb(_ToolkitDbSessionMixin):
        async def assign_tool_to_agent(self, agent_id, tool_id, *, session):
            assignments.append((agent_id, tool_id))

        def async_session_factory(self):
            return _CommitCheckingSession()

    async def fake_archive(**kwargs):
        archived.update(kwargs)
        return "toolkits/modules/acme-tools/deadbeef/module.ts"

    async def fake_create_tool(**kwargs):
        created_kwargs.update(kwargs)
        return ToolData(
            id="tool-1",
            name=kwargs["name"],
            description=kwargs["description"],
            function_code=kwargs["function_code"],
            source=kwargs["source"],
            configuration={
                "sandbox_mode": kwargs.get("sandbox_mode"),
                "export_name": kwargs.get("export_name"),
                "integration_dependencies": kwargs.get("integration_dependencies"),
                "network_allowlist": kwargs.get("network_allowlist"),
            },
            metadata=kwargs.get("metadata"),
        )

    monkeypatch.setattr(module, "_archive_module_source", fake_archive)

    async def fake_load_existing(*_args, **_kwargs):
        return {}

    monkeypatch.setattr(module, "_load_existing_module_tools", fake_load_existing)

    async def fake_lock(*_args, **_kwargs):
        return None

    monkeypatch.setattr(module, "_lock_tool_names_for_import", fake_lock)

    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    async def fake_get_database():
        return _CommitCheckingDb()

    monkeypatch.setattr(module, "get_database", fake_get_database)
    register_dependencies = module.register_customer_tool_integration_dependencies

    def record_registration(name: str, dependencies: list[dict[str, str]]) -> None:
        registrations.append((name, dependencies))
        register_dependencies(name, dependencies)

    monkeypatch.setattr(module, "register_customer_tool_integration_dependencies", record_registration)

    result = await module.import_customer_toolkit(
        tenant_id="tenant-a",
        user_id="user-1",
        agent_id="agent-1",
        source=_SAMPLE_SOURCE,
        module_name="acme-tools",
        assign_to_agent=assign_to_agent,
    )

    assert assignments == ([("agent-1", "tool-1")] if assign_to_agent else [])
    assert archived["module_name"] == "acme-tools"
    assert created_kwargs["sandbox_mode"] == "deno"
    assert created_kwargs["function_code"] == ""
    assert created_kwargs["export_name"] == "customer_echo"
    assert created_kwargs["network_allowlist"] == ["api.example.com"]
    assert created_kwargs["source"] == "toolkit"
    assert created_kwargs["integration_dependencies"] == [
        {"integration_id": "perplexity", "mode": "required"},
    ]
    assert registrations == [
        (
            "customer_echo",
            [{"integration_id": "perplexity", "mode": "required"}],
        )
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
            source="toolkit",
            configuration={
                "sandbox_mode": "deno",
                "export_name": "customer_echo",
                "integration_dependencies": [{"integration_id": "perplexity", "mode": "required"}],
                "network_allowlist": ["api.example.com"],
            },
            metadata={"module_name": "acme-tools"},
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
        source="toolkit",
        is_active=False,
        metadata={
            "module_name": "acme-tools",
            "inactive_reason": "deleted",
            "version": 2,
        },
    )
    update_called = False
    reactivate_called = False

    async def fake_archive(**_kwargs):
        return "toolkits/modules/acme-tools/deadbeef/module.ts"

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
            source="toolkit",
            is_active=False,
            metadata={"module_name": "acme-tools", "version": 3},
            configuration=kwargs.get("configuration_patch"),
        )

    async def fake_get_tool(tool_id, *, session=None):
        assert tool_id == "tool-1"
        return ToolData(
            id="tool-1",
            name="customer_echo",
            description="Echo a value.",
            function_code="",
            source="toolkit",
            is_active=True,
            metadata={"module_name": "acme-tools", "version": 3},
        )

    async def fake_reactivate_tool(_session, tool_id):
        nonlocal reactivate_called
        reactivate_called = True
        assert tool_id == "tool-1"

    async def fake_create_tool(**_kwargs):
        raise AssertionError("create_tool should not run when an uninstalled tool row already exists")

    monkeypatch.setattr(module, "_archive_module_source", fake_archive)
    monkeypatch.setattr(module, "_load_existing_module_tools", fake_load_existing)

    async def fake_lock(*_args, **_kwargs):
        return None

    monkeypatch.setattr(module, "_lock_tool_names_for_import", fake_lock)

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
        agent_id="agent-1",
        source=_SAMPLE_SOURCE,
        module_name="acme-tools",
    )

    assert update_called is True
    assert reactivate_called is True
    assert result.tools[0].status == "updated"
    assert result.tools[0].name == "customer_echo"


class _ConflictLookupSession(_NoopAsyncSession):
    def __init__(self, row: object) -> None:
        self._row = row
        self.params: dict[str, Any] | None = None

    async def execute(self, _statement, params=None, **_kwargs):
        self.params = params
        return SimpleNamespace(first=lambda: self._row)


@pytest.mark.asyncio
async def test_reject_conflicting_tool_name_allows_unused_name() -> None:
    session = _ConflictLookupSession(None)

    await module._reject_conflicting_tool_name(session, "customer_echo", "acme-tools")

    assert session.params == {"name": "customer_echo"}


@pytest.mark.asyncio
async def test_reject_conflicting_tool_name_blocks_non_toolkit_owner() -> None:
    session = _ConflictLookupSession(SimpleNamespace(source="system", module_name=None))

    with pytest.raises(module.CustomerToolkitError, match="already exists in the system catalog"):
        await module._reject_conflicting_tool_name(session, "customer_echo", "acme-tools")


@pytest.mark.asyncio
async def test_reject_conflicting_tool_name_blocks_other_module_owner() -> None:
    session = _ConflictLookupSession(SimpleNamespace(source="toolkit", module_name="other-tools"))

    with pytest.raises(module.CustomerToolkitError, match="not owned by module 'acme-tools'"):
        await module._reject_conflicting_tool_name(session, "customer_echo", "acme-tools")


@pytest.mark.asyncio
async def test_reject_conflicting_tool_name_allows_same_module_toolkit_row() -> None:
    session = _ConflictLookupSession(SimpleNamespace(source="toolkit", module_name="acme-tools"))

    await module._reject_conflicting_tool_name(session, "customer_echo", "acme-tools")


@pytest.mark.asyncio
async def test_uninstall_customer_toolkit_marks_tools_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = ToolData(
        id="tool-1",
        name="customer_echo",
        description="Echo",
        function_code="",
        source="toolkit",
        metadata={"module_name": "acme-tools"},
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
async def test_reactivate_tool_only_restores_the_global_catalog_row() -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_NoopAsyncSession):
        async def execute(self, statement, params=None, **_kwargs):
            executed.append((str(statement), params or {}))
            return None

    await module._reactivate_tool(
        _RecordingSession(),
        "tool-1",
    )

    assert len(executed) == 1
    statement, params = executed[0]
    assert "UPDATE tools" in statement
    assert "source = 'toolkit'" in statement
    assert "agent_tools" not in statement
    assert params == {"tool_id": "tool-1"}

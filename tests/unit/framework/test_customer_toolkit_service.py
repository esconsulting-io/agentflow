from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agentflow_core.database.connection import tenant_context
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.integrations.tool_dependencies import IntegrationDependencyMode, IntegrationToolDependency
from agentflow_core.models.tool_data import ToolData
from agentflow_core.tools import customer_toolkit_service as module
from agentflow_core.tools.tool_service import tool_runtime_from_data
from tests.fixtures.prerequisites import sugarbun_runtime  # noqa: F401 - pytest fixture

requires_sugarbun = pytest.mark.usefixtures("sugarbun_runtime")

_SAMPLE_SOURCE = """
/**
 * @tool
 * @name customer_echo
 * @description Echo a value.
 * @param value - Input value
 * @allowNet ["api.example.com"]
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


def _hidden_tool_parser(*_args: object, **_kwargs: object) -> list[SimpleNamespace]:
    return [SimpleNamespace(name="hidden_tool", args_schema=lambda: {})]


class _RecordingS3Service:
    def __init__(self, key: str = "toolkits/modules/acme-tools/deadbeef/module.ts") -> None:
        self.upload_bytes = AsyncMock(return_value=key)


def _toolkit_row(*, archived_at: datetime | None = None, version: int = 1) -> SimpleNamespace:
    return SimpleNamespace(
        id="tool-1",
        created_by_user_id="user-1",
        name="customer_echo",
        description="Old echo",
        function_code="",
        configuration={},
        source="toolkit",
        created_at=None,
        updated_at=None,
        available=True,
        is_public=True,
        archived_at=archived_at,
        extra_metadata={"module_name": "acme-tools", "version": version},
    )


def _is_module_tools_query(sql: str) -> bool:
    return "SELECT *" in sql and "extra_metadata->>'module_name' = :module_name" in sql


@pytest.fixture(autouse=True)
async def toolkit_tenant():
    async with tenant_context("toolkit-test"):
        yield


@requires_sugarbun
def test_preview_customer_toolkit_source_accepts_jsdoc_module() -> None:
    preview = module.preview_customer_toolkit_source(_SAMPLE_SOURCE, module_name="acme-tools")

    assert preview["valid"] is True
    assert preview["module_name"] == "acme-tools"
    assert preview["tools"][0]["name"] == "customer_echo"
    assert preview["tools"][0]["network_allowlist"] == ["api.example.com"]


def test_toolkit_preview_rejects_policy_hidden_generated_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "parse_sandbox_tools_from_source", _hidden_tool_parser)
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
    monkeypatch.setattr(module, "parse_sandbox_tools_from_source", _hidden_tool_parser)
    s3_service = _RecordingS3Service()
    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: s3_service)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={"hidden_tool"})

        with pytest.raises(module.CustomerToolkitError, match="unavailable"):
            await module.import_customer_toolkit(
                principal=SimpleNamespace(
                    tenant_name=module.require_resolved_tenant_name(), user_id="user-a", principal_kind="human"
                ),
                agent_id="agent-a",
                source="export function hidden_tool() {}",
                module_name="hidden-tools",
            )
    finally:
        extension_contribution_registry.restore(snapshot)

    s3_service.upload_bytes.assert_not_awaited()


@pytest.mark.asyncio
@requires_sugarbun
@pytest.mark.parametrize("assign_to_agent", [True, False])
async def test_import_customer_toolkit_persists_sandbox_tools(
    monkeypatch: pytest.MonkeyPatch, assign_to_agent: bool
) -> None:
    created_kwargs: dict[str, Any] = {}
    s3_service = _RecordingS3Service()
    assignments: list[tuple[str, str]] = []

    class _AssignmentRecordingDb(_ToolkitDbSessionMixin):
        async def assign_tool_to_agent(self, agent_id, tool_id, *, session):
            assignments.append((agent_id, tool_id))

    async def fake_create_tool(**kwargs):
        created_kwargs.update(kwargs)
        return ToolData(
            is_public=True,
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

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: s3_service)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    async def fake_get_database():
        return _AssignmentRecordingDb()

    monkeypatch.setattr(module, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", fake_get_database)

    result = await module.import_customer_toolkit(
        principal=SimpleNamespace(
            tenant_name=module.require_resolved_tenant_name(), user_id="user-1", principal_kind="human"
        ),
        agent_id="agent-1",
        source=_SAMPLE_SOURCE,
        module_name="acme-tools",
        assign_to_agent=assign_to_agent,
    )

    assert assignments == ([("agent-1", "tool-1")] if assign_to_agent else [])
    s3_service.upload_bytes.assert_awaited_once()
    assert s3_service.upload_bytes.await_args.kwargs["metadata"]["module_name"] == "acme-tools"
    assert created_kwargs["sandbox_mode"] == "sugarbun"
    assert created_kwargs["function_code"] == ""
    assert created_kwargs["export_name"] == "customer_echo"
    assert created_kwargs["network_allowlist"] == ["api.example.com"]
    assert created_kwargs["source"] == "toolkit"
    assert created_kwargs["integration_dependencies"] == [
        {"integration_id": "perplexity", "mode": "required"},
    ]
    assert result.tools[0].export_name == "customer_echo"


def test_tool_runtime_from_data_carries_customer_integration_dependencies() -> None:
    tool = tool_runtime_from_data(
        ToolData(
            is_public=True,
            id="tool-1",
            name="customer_echo",
            description="Echo",
            function_code="",
            source="toolkit",
            configuration={
                "sandbox_mode": "sugarbun",
                "export_name": "customer_echo",
                "integration_dependencies": [{"integration_id": "perplexity", "mode": "required"}],
                "network_allowlist": ["api.example.com"],
            },
            metadata={"module_name": "acme-tools"},
        )
    )

    assert tool.sandbox_mode == "sugarbun"
    assert tool.runtime_configuration["export_name"] == "customer_echo"
    assert tool.toolkit_integration_dependencies == (
        IntegrationToolDependency(
            integration_id="perplexity", tool_name="customer_echo", mode=IntegrationDependencyMode.REQUIRED
        ),
    )


@pytest.mark.asyncio
@requires_sugarbun
async def test_import_customer_toolkit_revives_uninstalled_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[tuple[str, dict[str, Any]]] = []
    update_called = False

    class _ArchivedToolSession(_NoopAsyncSession):
        async def execute(self, statement, params=None, **_kwargs):
            sql = str(statement)
            executed.append((sql, params or {}))
            if _is_module_tools_query(sql):
                return SimpleNamespace(
                    fetchall=lambda: [_toolkit_row(archived_at=datetime(2026, 1, 1), version=2)],
                )
            return _NoopResult()

    class _ArchivedToolDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _ArchivedToolSession()

    async def fake_update_tool(tool_id, **kwargs):
        nonlocal update_called
        update_called = True
        assert tool_id == "tool-1"
        assert kwargs["description"] == "Echo a value."
        return ToolData(
            is_public=True,
            id="tool-1",
            name="customer_echo",
            description=kwargs["description"],
            function_code="",
            source="toolkit",
            archived_at=datetime(2026, 1, 1),
            metadata={"module_name": "acme-tools", "version": 3},
            configuration=kwargs.get("configuration_patch"),
        )

    async def fake_get_tool(tool_id, *, session=None):
        assert tool_id == "tool-1"
        return ToolData(
            is_public=True,
            id="tool-1",
            name="customer_echo",
            description="Echo a value.",
            function_code="",
            source="toolkit",
            metadata={"module_name": "acme-tools", "version": 3},
        )

    async def fake_create_tool(**_kwargs):
        raise AssertionError("create_tool should not run when an uninstalled tool row already exists")

    monkeypatch.setattr(module, "get_s3_service", lambda _tenant_id: _RecordingS3Service())
    monkeypatch.setattr(module.ToolService, "update_tool", fake_update_tool)
    monkeypatch.setattr(module.ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(module.ToolService, "create_tool", fake_create_tool)

    async def fake_get_database():
        return _ArchivedToolDb()

    monkeypatch.setattr(module, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", fake_get_database)

    result = await module.import_customer_toolkit(
        principal=SimpleNamespace(
            tenant_name=module.require_resolved_tenant_name(), user_id="user-1", principal_kind="human"
        ),
        agent_id="agent-1",
        source=_SAMPLE_SOURCE,
        module_name="acme-tools",
    )

    assert update_called is True
    module_tool_lookups = [params for sql, params in executed if _is_module_tools_query(sql)]
    assert module_tool_lookups == [{"source": "toolkit", "module_name": "acme-tools"}]
    restores = [params for sql, params in executed if "SET archived_at = NULL" in sql]
    assert restores == [{"tool_id": "tool-1"}]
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
    executed: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_NoopAsyncSession):
        async def execute(self, statement, params=None, **_kwargs):
            sql = str(statement)
            executed.append((sql, params or {}))
            if _is_module_tools_query(sql):
                return SimpleNamespace(fetchall=lambda: [_toolkit_row()])
            return None

    class _RecordingDb(_ToolkitDbSessionMixin):
        def async_session_factory(self):
            return _RecordingSession()

    async def fake_get_database():
        return _RecordingDb()

    monkeypatch.setattr(module, "AgentCatalogStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", fake_get_database)

    result = await module.uninstall_customer_toolkit(
        "acme-tools",
        principal=SimpleNamespace(
            tenant_name=module.require_resolved_tenant_name(), user_id="user-1", principal_kind="human"
        ),
    )

    assert result.module_name == "acme-tools"
    assert result.removed_tools == ["customer_echo"]
    module_tool_lookups = [params for statement, params in executed if _is_module_tools_query(statement)]
    assert module_tool_lookups == [{"source": "toolkit", "module_name": "acme-tools"}]
    assert any("SET archived_at = CURRENT_TIMESTAMP" in statement for statement, _params in executed)
    assignment_update_sql = next(statement for statement, _params in executed if "UPDATE agent_tools" in statement)
    assert "assignment_source" not in assignment_update_sql


@pytest.mark.asyncio
async def test_restore_tool_only_restores_the_global_catalog_row() -> None:
    executed: list[tuple[str, dict[str, Any]]] = []

    class _RecordingSession(_NoopAsyncSession):
        async def execute(self, statement, params=None, **_kwargs):
            executed.append((str(statement), params or {}))
            return None

    await module._restore_tool(
        _RecordingSession(),
        "tool-1",
    )

    assert len(executed) == 1
    statement, params = executed[0]
    assert "UPDATE tools" in statement
    assert "source = 'toolkit'" in statement
    assert "agent_tools" not in statement
    assert params == {"tool_id": "tool-1"}

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.services import tool_service
from framework.services.tool_service import (
    TOOL_INACTIVE_REASON_DELETED,
    TOOL_INACTIVE_REASON_GLOBAL_DISABLED,
    ToolData,
    ToolService,
)

_EXPECTED_METADATA_OBJECT_SQL = (
    "CASE WHEN jsonb_typeof(extra_metadata) = 'object' THEN extra_metadata ELSE '{}'::jsonb END"
)
_JS_FUNCTION = "export function custom_lookup(query) { return { query }; }"


class _FakeResult:
    def __init__(self, *, rowcount: int = 1, scalar_value: int | None = None, row=None, rows=None) -> None:  # noqa: ANN001
        self.rowcount = rowcount
        self._scalar_value = scalar_value
        self._row = row
        self._rows = rows or []

    def scalar(self) -> int | None:
        return self._scalar_value

    def fetchone(self):  # noqa: ANN201
        return self._row

    def fetchall(self):  # noqa: ANN201
        return self._rows


class _FakeSession:
    def __init__(self, *, active_assignment_count: int = 0, select_row=None, select_rows=None, update_row=None) -> None:  # noqa: ANN001
        self.active_assignment_count = active_assignment_count
        self.select_row = select_row
        self.select_rows = select_rows or []
        self.update_row = update_row
        self.executions: list[tuple[str, dict[str, object]]] = []
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        return None

    async def execute(self, statement, params: dict[str, object] | None = None) -> _FakeResult:  # noqa: ANN001
        sql = str(statement)
        self.executions.append((sql, dict(params or {})))
        if "SELECT name FROM tools WHERE id = :tool_id" in sql:
            return _FakeResult(row=SimpleNamespace(name="custom_lookup"))
        if "SELECT * FROM tools WHERE id = :tool_id" in sql:
            return _FakeResult(row=self.select_row)
        if "WHERE id = ANY" in sql:
            return _FakeResult(rows=self.select_rows)
        if "COUNT(*) FROM agent_tools" in sql:
            return _FakeResult(scalar_value=self.active_assignment_count)
        if "SET configuration = CAST(:configuration AS jsonb)" in sql:
            return _FakeResult(rowcount=1, row=self.update_row)
        return _FakeResult(rowcount=1)

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


class _FakeDB:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def async_session_factory(self) -> _FakeSession:
        return self.session


def _tool_data(*, source: str = "custom", version: int = 1) -> ToolData:
    return ToolData(
        id="tool-1",
        created_by_user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        configuration={
            "secure_execution": True,
            "sandbox_mode": "deno",
            "export_name": "custom_lookup",
            "credentials": {"existing": "value"},
        },
        source=source,
        metadata={"version": version},
    )


def _tool_row(*, configuration: dict[str, object] | None = None, metadata: dict[str, object] | None = None):
    return SimpleNamespace(
        id="tool-1",
        created_by_user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        configuration=configuration or {},
        source="custom",
        created_at=None,
        updated_at=None,
        is_active=True,
        extra_metadata=metadata or {},
    )


@pytest.mark.asyncio
async def test_list_tools_by_ids_uses_one_query_and_preserves_requested_order(monkeypatch):
    first = _tool_row()
    second = SimpleNamespace(**(vars(first) | {"id": "tool-2", "name": "second_lookup"}))
    session = _FakeSession(select_rows=[first, second])
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(session)))

    tools = await ToolService.list_tools_by_ids(["tool-2", "tool-1"])

    assert [tool.id for tool in tools] == ["tool-2", "tool-1"]
    assert len(session.executions) == 1
    assert session.executions[0][1] == {"tool_ids": ["tool-2", "tool-1"]}


@pytest.mark.asyncio
async def test_create_tool_persists_user_tool_with_encrypted_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    saved_tools: list[ToolData] = []

    async def _save_tool(tool: ToolData, *, session=None) -> bool:  # noqa: ANN001
        assert session is None
        saved_tools.append(tool)
        return True

    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(tool_service, "_encrypt_tool_credentials", lambda value: {"encrypted": value})
    monkeypatch.setattr(ToolService, "_save_tool", _save_tool)

    created = await ToolService.create_tool(
        user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        export_name="custom_lookup",
        credentials={"api_key": "secret"},
        integration_dependencies=[{"provider_id": "perplexity", "capability": "web_search"}],
        require_approval=True,
        evictable=True,
    )

    assert saved_tools == [created]
    assert created.source == "custom"
    assert created.created_by_user_id == "auth0|user"
    assert created.configuration["credentials"] == {"encrypted": {"api_key": "secret"}}
    assert created.configuration["integration_dependencies"] == [
        {
            "provider_id": "perplexity",
            "required": True,
            "visibility": "catalog",
            "capability": "web_search",
        }
    ]
    assert created.configuration["require_approval"] is True
    assert created.configuration["evictable"] is True
    assert created.metadata == {
        "ui_created": True,
        "created_via": "api",
        "version": 1,
    }


@pytest.mark.asyncio
async def test_create_tool_canonicalizes_omitted_integration_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved_tools: list[ToolData] = []

    async def _save_tool(tool: ToolData, *, session=None) -> bool:  # noqa: ANN001
        assert session is None
        saved_tools.append(tool)
        return True

    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(ToolService, "_save_tool", _save_tool)

    created = await ToolService.create_tool(
        user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        export_name="custom_lookup",
    )

    assert saved_tools == [created]
    assert created.configuration["integration_dependencies"] == []


@pytest.mark.asyncio
async def test_create_tool_rejects_reserved_blocking_before_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    save_tool = AsyncMock()
    monkeypatch.setattr(tool_service, "get_database", get_database)
    monkeypatch.setattr(ToolService, "_save_tool", save_tool)

    with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
        await ToolService.create_tool(
            user_id="auth0|user",
            name="custom_lookup",
            description="Lookup a thing",
            function_code="export function custom_lookup(query, blocking) { return { query, blocking }; }",
            export_name="custom_lookup",
            args_schema={
                "type": "object",
                "properties": {"query": {"type": "string"}, "blocking": {"type": "boolean"}},
            },
        )

    get_database.assert_not_awaited()
    save_tool.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_tool_encrypts_credentials_and_checks_expected_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = _tool_data(version=3)
    updated = _tool_data(version=4)
    fake_session = _FakeSession()

    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(side_effect=[existing, updated]))
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))
    monkeypatch.setattr(tool_service, "_encrypt_tool_credentials", lambda value: {"encrypted": value})

    result = await ToolService.update_tool(
        "tool-1",
        description=None,
        configuration_patch={"credentials": {"api_key": "new"}, "secure_execution": True},
        expected_version=3,
    )

    assert result == updated
    assert fake_session.commits == 1
    sql, params = next(
        (sql, params) for sql, params in fake_session.executions if "COALESCE((extra_metadata->>'version')::int" in sql
    )
    assert "COALESCE((extra_metadata->>'version')::int, 1) = :expected_version" in sql
    assert params["expected_version"] == 3
    assert params["description"] is None
    assert json.loads(params["configuration"])["credentials"] == {"encrypted": {"api_key": "new"}}
    assert json.loads(params["metadata"])["version"] == 4


@pytest.mark.asyncio
async def test_update_tool_persists_integration_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _tool_data(version=3)
    updated = _tool_data(version=4)
    fake_session = _FakeSession()

    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(side_effect=[existing, updated]))
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    result = await ToolService.update_tool(
        "tool-1",
        configuration_patch={
            "integration_dependencies": [{"provider_id": "openweather", "capability": "current_weather"}],
        },
        expected_version=3,
    )

    assert result == updated
    _, params = next(
        (sql, params) for sql, params in fake_session.executions if "COALESCE((extra_metadata->>'version')::int" in sql
    )
    assert json.loads(params["configuration"])["integration_dependencies"] == [
        {
            "provider_id": "openweather",
            "required": True,
            "visibility": "catalog",
            "capability": "current_weather",
        }
    ]


@pytest.mark.asyncio
async def test_update_tool_rejects_reserved_blocking_before_database_update(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(version=2)))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
        await ToolService.update_tool(
            "tool-1",
            function_code="export function custom_lookup(blocking) { return blocking; }",
            configuration_patch={
                "args_schema": {
                    "type": "object",
                    "properties": {"blocking": {"type": "boolean"}},
                }
            },
            expected_version=2,
        )

    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_tool_rejects_stale_expected_version(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(version=2)))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(RuntimeError, match="Tool version conflict"):
        await ToolService.update_tool("tool-1", expected_version=99)

    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_tool_rejects_system_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(source="system")))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(PermissionError, match="Cannot edit system tools"):
        await ToolService.update_tool("tool-1", description="new")

    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_set_tool_active_marks_reversible_global_disabled_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tool_service, "get_agent_tool_requirements", AsyncMock(return_value={}))
    fake_session = _FakeSession()

    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    assert await ToolService.set_tool_active("tool-1", False) is None

    sql, params = next((sql, params) for sql, params in fake_session.executions if "jsonb_set" in sql)
    assert "jsonb_set" in sql
    assert _EXPECTED_METADATA_OBJECT_SQL in sql
    assert "COALESCE(extra_metadata, '{}'::jsonb)" not in sql
    assert "COALESCE(extra_metadata->>'inactive_reason', '') <> :deleted_reason" in sql
    assert params["inactive_reason"] == TOOL_INACTIVE_REASON_GLOBAL_DISABLED
    assert params["deleted_reason"] == TOOL_INACTIVE_REASON_DELETED
    assert params["enabled"] is False
    assert fake_session.commits == 1


@pytest.mark.asyncio
async def test_set_tool_active_clears_reversible_global_disabled_state(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = _FakeSession()

    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    assert await ToolService.set_tool_active("tool-1", True) is None

    sql, params = next((sql, params) for sql, params in fake_session.executions if "UPDATE tools" in sql)
    assert f"({_EXPECTED_METADATA_OBJECT_SQL}) - 'inactive_reason'" in sql
    assert "COALESCE(extra_metadata, '{}'::jsonb)" not in sql
    assert params["deleted_reason"] == TOOL_INACTIVE_REASON_DELETED
    assert params["enabled"] is True
    assert fake_session.commits == 1


@pytest.mark.asyncio
async def test_set_tool_approval_config_updates_catalog_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = _FakeSession(
        select_row=_tool_row(
            configuration={
                "tags": ["web"],
                "require_approval": False,
                "approval_timeout": 300,
            }
        ),
        update_row=_tool_row(
            configuration={
                "tags": ["web"],
                "require_approval": True,
                "approval_timeout": 180,
            }
        ),
    )

    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    result = await ToolService.set_tool_approval_config(
        "6f0b8f3e-2c1d-4a8e-9b7f-1d2e3f4a5b6c",
        require_approval=True,
        approval_timeout=180,
    )

    assert result is not None
    assert result.configuration == {
        "tags": ["web"],
        "require_approval": True,
        "approval_timeout": 180,
    }
    assert fake_session.commits == 1
    select_sql, select_params = next(
        (sql, params) for sql, params in fake_session.executions if "SELECT * FROM tools WHERE id = :tool_id" in sql
    )
    update_sql, update_params = next((sql, params) for sql, params in fake_session.executions if "UPDATE tools" in sql)
    assert "SELECT * FROM tools WHERE id = :tool_id" in select_sql
    assert select_params["tool_id"] == "6f0b8f3e-2c1d-4a8e-9b7f-1d2e3f4a5b6c"
    assert "UPDATE tools" in update_sql
    assert "configuration = CAST(:configuration AS jsonb)" in update_sql
    assert update_params["deleted_reason"] == TOOL_INACTIVE_REASON_DELETED
    assert json.loads(update_params["configuration"]) == {
        "tags": ["web"],
        "require_approval": True,
        "approval_timeout": 180,
    }


@pytest.mark.asyncio
async def test_delete_tool_soft_deletes_unassigned_user_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = _FakeSession(active_assignment_count=0)

    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data()))
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    assert await ToolService.delete_tool("tool-1") is True

    sql_statements = [sql for sql, _params in fake_session.executions]
    assert any("pg_advisory_xact_lock" in sql for sql in sql_statements)
    assert any("UPDATE tools" in sql and "source <> 'system'" in sql for sql in sql_statements)
    assert any(_EXPECTED_METADATA_OBJECT_SQL in sql for sql in sql_statements)
    assert all("COALESCE(extra_metadata, '{}'::jsonb)" not in sql for sql in sql_statements)
    assert any("UPDATE agent_tools" in sql for sql in sql_statements)
    assignment_update_sql = next(sql for sql in sql_statements if "UPDATE agent_tools" in sql)
    assert "assignment_source" not in assignment_update_sql
    tool_update_params = next(params for sql, params in fake_session.executions if "UPDATE tools" in sql)
    assert tool_update_params["inactive_reason"] == TOOL_INACTIVE_REASON_DELETED
    assert fake_session.commits == 1


@pytest.mark.asyncio
async def test_delete_tool_rejects_system_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(source="system")))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(PermissionError, match="Cannot delete system tools"):
        await ToolService.delete_tool("tool-1")

    get_database.assert_not_awaited()

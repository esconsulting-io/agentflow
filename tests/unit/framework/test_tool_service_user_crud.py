from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.models.tool_data import ToolData
from agentflow_core.tools import tool_service
from agentflow_core.tools.tool_service import ToolService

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

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """An owned transaction commits on a clean exit and rolls back when the block raises."""
        try:
            yield
        except BaseException:
            await self.rollback()
            raise
        await self.commit()


class _FakeDB:
    def __init__(self, session: _FakeSession) -> None:
        self.session = session

    def async_session_factory(self) -> _FakeSession:
        return self.session


def _tool_data(*, source: str = "custom", version: int = 1) -> ToolData:
    return ToolData(
        is_public=True,
        id="tool-1",
        created_by_user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        configuration={
            "secure_execution": True,
            "sandbox_mode": "sugarbun",
            "export_name": "custom_lookup",
            "client_dependencies": ["example_crm"],
        },
        source=source,
        metadata={"version": version},
    )


def _inserted_tools(session: _FakeSession) -> list[dict[str, object]]:
    return [params for sql, params in session.executions if "INSERT INTO tools" in sql]


def _assert_inserted_exactly(session: _FakeSession, tool: ToolData) -> None:
    inserted = _inserted_tools(session)
    assert len(inserted) == 1
    row = inserted[0]
    assert row["tool_id"] == tool.id
    assert row["created_by_user_id"] == tool.created_by_user_id
    assert row["name"] == tool.name
    assert row["description"] == tool.description
    assert row["function_code"] == tool.function_code
    assert row["source"] == tool.source
    assert row["available"] == tool.available
    assert row["archived_at"] == tool.archived_at
    assert json.loads(str(row["configuration"])) == tool.configuration
    assert json.loads(str(row["metadata"])) == tool.metadata
    assert session.commits == 1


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
        available=True,
        is_public=True,
        archived_at=None,
        extra_metadata=metadata or {},
    )


async def test_list_tools_by_ids_uses_one_query_and_preserves_requested_order(monkeypatch):
    first = _tool_row()
    second = SimpleNamespace(**(vars(first) | {"id": "tool-2", "name": "second_lookup"}))
    session = _FakeSession(select_rows=[first, second])
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(session)))

    tools = await ToolService.list_tools_by_ids(["tool-2", "tool-1"])

    assert [tool.id for tool in tools] == ["tool-2", "tool-1"]
    assert len(session.executions) == 1
    assert session.executions[0][1] == {"tool_ids": ["tool-2", "tool-1"]}


async def test_create_tool_persists_user_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(session)))

    created = await ToolService.create_tool(
        is_public=True,
        user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        export_name="custom_lookup",
        integration_dependencies=[{"provider_id": "perplexity", "capability": "web_search"}],
        require_approval=True,
        evictable=True,
    )

    _assert_inserted_exactly(session, created)
    assert created.source == "custom"
    assert created.created_by_user_id == "auth0|user"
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


async def test_create_tool_canonicalizes_omitted_integration_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession()
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(session)))

    created = await ToolService.create_tool(
        is_public=True,
        user_id="auth0|user",
        name="custom_lookup",
        description="Lookup a thing",
        function_code=_JS_FUNCTION,
        export_name="custom_lookup",
    )

    _assert_inserted_exactly(session, created)
    assert created.configuration["integration_dependencies"] == []


async def test_create_tool_rejects_reserved_blocking_before_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(ValueError, match="parameter 'blocking' is reserved"):
        await ToolService.create_tool(
            is_public=True,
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


async def test_update_tool_keeps_stored_configuration_and_checks_expected_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = _tool_data(version=3)
    updated = _tool_data(version=4)
    fake_session = _FakeSession()

    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(side_effect=[existing, updated]))
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    result = await ToolService.update_tool(
        "tool-1",
        description=None,
        configuration_patch={"secure_execution": True},
        expected_version=3,
    )

    assert result == updated
    assert fake_session.commits == 1
    sql, params = next(
        (sql, params) for sql, params in fake_session.executions if "revision = :expected_version" in sql
    )
    assert "revision = :expected_version" in sql
    assert params["expected_version"] == 3
    assert params["description"] is None
    assert json.loads(params["configuration"])["client_dependencies"] == ["example_crm"]
    assert json.loads(params["metadata"])["version"] == 4


async def test_update_tool_persists_integration_dependencies(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _tool_data(version=3)
    updated = _tool_data(version=4)
    fake_session = _FakeSession()

    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(side_effect=[existing, updated]))
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    result = await ToolService.update_tool(
        "tool-1",
        configuration_patch={
            "integration_dependencies": [{"provider_id": "youtube", "capability": "video_search"}],
        },
        expected_version=3,
    )

    assert result == updated
    _, params = next((sql, params) for sql, params in fake_session.executions if "revision = :expected_version" in sql)
    assert json.loads(params["configuration"])["integration_dependencies"] == [
        {
            "provider_id": "youtube",
            "required": True,
            "visibility": "catalog",
            "capability": "video_search",
        }
    ]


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


async def test_update_tool_rejects_stale_expected_version(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(version=2)))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(RuntimeError, match="Tool version conflict"):
        await ToolService.update_tool("tool-1", expected_version=99)

    get_database.assert_not_awaited()


async def test_update_tool_rejects_system_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(source="system")))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(PermissionError, match="Cannot edit system tools"):
        await ToolService.update_tool("tool-1", description="new")

    get_database.assert_not_awaited()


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
    assert "archived_at IS NULL" in update_sql
    assert json.loads(update_params["configuration"]) == {
        "tags": ["web"],
        "require_approval": True,
        "approval_timeout": 180,
    }


async def test_archive_tool_archives_unassigned_user_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_session = _FakeSession(active_assignment_count=0)

    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data()))
    monkeypatch.setattr(tool_service, "get_database", AsyncMock(return_value=_FakeDB(fake_session)))

    assert await ToolService.archive_tool("tool-1") is True

    sql_statements = [sql for sql, _params in fake_session.executions]
    assert any("pg_advisory_xact_lock" in sql for sql in sql_statements)
    assert any("UPDATE tools SET archived_at = :now" in sql and "source <> 'system'" in sql for sql in sql_statements)
    assert any("UPDATE agent_tools" in sql for sql in sql_statements)
    assignment_update_sql = next(sql for sql in sql_statements if "UPDATE agent_tools" in sql)
    assert "assignment_source" not in assignment_update_sql
    assert fake_session.commits == 1


async def test_archive_tool_rejects_system_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    get_database = AsyncMock()
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=_tool_data(source="system")))
    monkeypatch.setattr(tool_service, "get_database", get_database)

    with pytest.raises(PermissionError, match="Cannot archive system tools"):
        await ToolService.archive_tool("tool-1")

    get_database.assert_not_awaited()

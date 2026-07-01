from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from scripts import seed_system_tools


class _FakeResult:
    def __init__(self, *, rowcount: int = 1, rows: list[object] | None = None) -> None:
        self.rowcount = rowcount
        self._rows = rows or []

    def fetchall(self) -> list[object]:
        return self._rows


class _FakeSession:
    def __init__(self) -> None:
        self.executions: list[tuple[str, dict[str, object]]] = []
        self.commits = 0

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        return None

    async def execute(self, statement, params: dict[str, object] | None = None) -> _FakeResult:  # noqa: ANN001
        self.executions.append((str(statement), dict(params or {})))
        return _FakeResult()

    async def commit(self) -> None:
        self.commits += 1


class _FakeDB:
    def __init__(self) -> None:
        self.session = _FakeSession()
        self.assigned_tools: list[tuple[str, str]] = []

    def async_session_factory(self) -> _FakeSession:
        return self.session

    async def get_agent_by_name(self, agent_name: str):
        return SimpleNamespace(id=f"agent-{agent_name}")

    async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
        self.assigned_tools.append((agent_id, tool_name))
        return True


def _registered_tool(name: str = "search_accounts") -> dict[str, object]:
    return {
        "name": name,
        "description": "Search accounts",
        "target_agent_names": ["MainAgent", "RecordsAgent"],
        "configuration": {"tags": ["records"], "target_agents": ["MainAgent", "RecordsAgent"]},
        "is_system_tool": True,
        "tool_type": "utility",
    }


def test_get_registered_tools_uses_registry_decorator_target_accessor(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeRegistry:
        def list_all_tools(self) -> list[object]:
            return [
                SimpleNamespace(
                    name="search_accounts",
                    description="Search accounts",
                    tags=["records"],
                    group="Records",
                    icon="database",
                    icon_type="heroicon",
                    icon_color=None,
                    icon_variant=None,
                    approval_config=None,
                )
            ]

        def get_decorator_tool_target_agents(self, tool_name: str) -> set[str]:
            assert tool_name == "search_accounts"
            return {"RecordsAgent", "MainAgent"}

    import framework.registry as registry_module

    monkeypatch.setattr(registry_module, "tool_registry", _FakeRegistry())

    assert seed_system_tools.get_registered_tools() == [
        {
            "name": "search_accounts",
            "description": "Search accounts",
            "target_agent_names": ["MainAgent", "RecordsAgent"],
            "configuration": {
                "tags": ["records"],
                "group": "Records",
                "icon": "database",
                "icon_type": "heroicon",
                "icon_color": None,
                "icon_variant": None,
                "target_agents": ["MainAgent", "RecordsAgent"],
            },
            "is_system_tool": True,
            "tool_type": "utility",
        }
    ]


@pytest.mark.asyncio
async def test_upsert_system_tool_writes_system_row_with_conflict_update() -> None:
    db = _FakeDB()
    tool_data = _registered_tool()
    tool_data["metadata"] = {"seeded": True}

    await seed_system_tools._upsert_system_tool(db=db, tool_data=tool_data)

    assert db.session.commits == 1
    sql, params = db.session.executions[0]
    assert "INSERT INTO tools" in sql
    assert "ON CONFLICT (name) DO UPDATE" in sql
    assert params["name"] == "search_accounts"
    assert params["is_system_tool"] is True
    assert json.loads(params["configuration"]) == {"tags": ["records"], "target_agents": ["MainAgent", "RecordsAgent"]}
    assert json.loads(params["metadata"]) == {"seeded": True}


@pytest.mark.asyncio
async def test_upsert_system_tool_defaults_missing_metadata_to_object() -> None:
    db = _FakeDB()

    await seed_system_tools._upsert_system_tool(db=db, tool_data=_registered_tool())

    _sql, params = db.session.executions[0]
    assert json.loads(params["metadata"]) == {}


@pytest.mark.asyncio
async def test_upsert_system_tool_rejects_non_object_metadata() -> None:
    db = _FakeDB()
    tool_data = _registered_tool()
    tool_data["metadata"] = []

    with pytest.raises(ValueError, match="System tool metadata must be a JSON object"):
        await seed_system_tools._upsert_system_tool(db=db, tool_data=tool_data)

    assert db.session.executions == []


@pytest.mark.asyncio
async def test_seed_tools_upserts_system_tool_and_assigns_targets(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    upsert_system_tool = AsyncMock()

    monkeypatch.setattr(seed_system_tools, "import_tool_modules", lambda _path: SimpleNamespace(loaded_count=1))
    monkeypatch.setattr(seed_system_tools, "get_registered_tools", lambda: [_registered_tool()])
    monkeypatch.setattr(seed_system_tools.ToolService, "get_tool_by_name", AsyncMock(return_value=None))
    monkeypatch.setattr(seed_system_tools, "_upsert_system_tool", upsert_system_tool)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=db))

    result = await seed_system_tools.seed_tools()

    upsert_system_tool.assert_awaited_once_with(db=db, tool_data=_registered_tool())
    assert db.assigned_tools == [
        ("agent-MainAgent", "search_accounts"),
        ("agent-RecordsAgent", "search_accounts"),
    ]
    assert result["tools_seeded"] == 1
    assert result["tools_updated"] == 0


@pytest.mark.asyncio
async def test_seed_tools_skips_existing_non_system_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    upsert_system_tool = AsyncMock()

    monkeypatch.setattr(seed_system_tools, "import_tool_modules", lambda _path: SimpleNamespace(loaded_count=1))
    monkeypatch.setattr(seed_system_tools, "get_registered_tools", lambda: [_registered_tool()])
    monkeypatch.setattr(
        seed_system_tools.ToolService,
        "get_tool_by_name",
        AsyncMock(return_value=SimpleNamespace(is_system_tool=False)),
    )
    monkeypatch.setattr(seed_system_tools, "_upsert_system_tool", upsert_system_tool)
    monkeypatch.setattr("framework.database.connection.get_database", AsyncMock(return_value=db))

    result = await seed_system_tools.seed_tools()

    upsert_system_tool.assert_not_awaited()
    assert db.assigned_tools == []
    assert result["tools_seeded"] == 0
    assert result["tools_updated"] == 0

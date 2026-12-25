"""Exact persisted agent-tool configuration contract."""

from __future__ import annotations

import pytest

from agentflow_core.database.agent_assignment_store import AgentAssignmentStore


class _Rows:
    def __init__(self, rows: list[tuple[str, object]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[str, object]]:
        return self._rows


class _Session:
    def __init__(self, rows: list[tuple[str, object]]) -> None:
        self.rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc) -> bool:
        return False

    async def execute(self, *_args, **_kwargs) -> _Rows:
        return _Rows(self.rows)


class _Catalog:
    def __init__(self, rows: list[tuple[str, object]]) -> None:
        self.rows = rows

    def async_session_factory(self) -> _Session:
        return _Session(self.rows)


@pytest.mark.asyncio
async def test_get_agent_tool_configs_returns_exact_json_objects() -> None:
    catalog = _Catalog([("search_web", {"execution_timeout": 15})])

    assert await AgentAssignmentStore(catalog).get_agent_tool_configs("agent-main") == {
        "search_web": {"execution_timeout": 15}
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [None, [], "{}", False])
async def test_get_agent_tool_configs_rejects_non_object_values(malformed: object) -> None:
    catalog = _Catalog([("search_web", malformed)])

    with pytest.raises(ValueError, match="agent_tools.config for tool 'search_web' must be a JSON object"):
        await AgentAssignmentStore(catalog).get_agent_tool_configs("agent-main")

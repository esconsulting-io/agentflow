from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.batch import job_store
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _MappingsResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _MappingsResult:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows


class _FakeSession:
    def __init__(self, results: list[Any]) -> None:
        self.calls: list[dict[str, Any]] = []
        self.results = results

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any]) -> Any:
        self.calls.append({"stmt": stmt, "params": params})
        return self.results.pop(0)


class _FakeDatabase:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def async_session_factory(self) -> _FakeSession:
        return self._session


@pytest.mark.asyncio
async def test_list_runnable_sub_agent_jobs_uses_one_narrow_bounded_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession(
        results=[
            _MappingsResult(
                [
                    {"id": "sub-agent-1", "tool_name": "ResearchAgent", "total_count": 2},
                    {"id": "sub-agent-2", "tool_name": None, "total_count": 2},
                ]
            )
        ]
    )
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    jobs, total = await job_store.list_runnable_sub_agent_jobs(
        user_id=canonical_test_user_id("job-store-runnable-scope"),
        tenant_id="tenant-a",
        conversation_id="conversation-1",
        agent_id="parent-agent",
        limit=10,
    )

    assert jobs == [
        {"task_id": "sub-agent-1", "tool_name": "ResearchAgent"},
        {"task_id": "sub-agent-2"},
    ]
    assert total == 2
    assert len(session.calls) == 1
    sql = str(session.calls[0]["stmt"])
    assert "COUNT(*) OVER ()" in sql
    assert "status IN ('queued', 'processing')" in sql
    assert "btrim(metadata->'config'->>'tool_call_id')" in sql
    assert "btrim(metadata->'config'->>'tool_name')" in sql
    assert "LIMIT :limit" in sql
    assert "total_items" not in sql
    assert session.calls[0]["params"] == {
        "user_id": canonical_test_user_id("job-store-runnable-scope"),
        "conversation_id": "conversation-1",
        "agent_id": "parent-agent",
        "tenant_id": "tenant-a",
        "limit": 10,
    }

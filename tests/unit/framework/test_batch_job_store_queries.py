from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest

from framework.batch import job_store

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _EmptyResult:
    def fetchall(self) -> list[Any]:
        return []


class _FakeSession:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _EmptyResult:
        self.calls.append({"stmt": stmt, "params": params})
        return _EmptyResult()


class _FakeDatabase:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    def async_session_factory(self) -> _FakeSession:
        return self._session


@pytest.mark.asyncio
async def test_get_pending_jobs_omits_tenant_predicate_when_unscoped(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    jobs = await job_store.get_pending_jobs(limit=25)

    assert jobs == []
    assert len(session.calls) == 1
    sql = str(session.calls[0]["stmt"])
    assert "WHERE status = 'queued'" in sql
    assert "metadata->>'tenant_id'" not in sql
    assert ":tenant_id IS NULL" not in sql
    assert session.calls[0]["params"] == {"limit": 25}


@pytest.mark.asyncio
async def test_get_pending_jobs_uses_typed_tenant_predicate_when_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _FakeSession()
    monkeypatch.setattr(job_store, "get_database", AsyncMock(return_value=_FakeDatabase(session)))

    jobs = await job_store.get_pending_jobs(tenant_id="tenant-a", limit=10)

    assert jobs == []
    assert len(session.calls) == 1
    sql = str(session.calls[0]["stmt"])
    assert "metadata->>'tenant_id' = CAST(:tenant_id AS text)" in sql
    assert ":tenant_id IS NULL" not in sql
    assert session.calls[0]["params"] == {"tenant_id": "tenant-a", "limit": 10}

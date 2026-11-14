from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.bootstrap.tenant_bootstrap import (
    _retire_removed_system_skills,
)
from tests.utils.postgresql_helpers import make_postgresql_db


class _FakeRowsResult:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def one_or_none(self):
        if len(self._rows) > 1:
            raise AssertionError("Expected at most one row")
        return self.first()

    def scalar(self):
        row = self.first()
        if row is None:
            return None
        if isinstance(row, tuple):
            return row[0]
        return row

    def scalar_one_or_none(self):
        return self.one_or_none()


class _FakeSessionFactory:
    def __init__(self, session: object) -> None:
        self._session = session

    def __call__(self):
        return self._session


class _FakeExistingAgentSession:
    def __init__(self, row: SimpleNamespace) -> None:
        self.row = row
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        if "pg_advisory_xact_lock" in str(stmt):
            return _FakeRowsResult([])
        return _FakeRowsResult([self.row])

    async def commit(self):
        self.commit_count += 1

    async def refresh(self, _row):
        pass


class _FakeRetireSystemSkillsSession:
    def __init__(self) -> None:
        self.execute_calls: list[dict[str, object]] = []
        self.commit_count = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params):
        self.execute_calls.append({"stmt": stmt, "params": params})
        return _FakeRowsResult([(2, 1)])

    async def commit(self):
        self.commit_count += 1


@pytest.mark.asyncio
async def test_upsert_agent_clear_none_keys_reaches_real_apply_updates():
    existing = SimpleNamespace(
        id="314c9222-262c-4110-822f-f81e34b7859f",
        name="MainAgent",
        system_prompt="stale prompt",
        custom_instructions="tenant note",
        updated_at=None,
        llm_config={},
        is_active=True,
    )
    session = _FakeExistingAgentSession(existing)
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(session)
    db._agent_to_data = lambda row: row  # type: ignore[method-assign]
    db.lock_agent_model_policy_in_session = AsyncMock()

    result = await db.upsert_agent(
        {
            "name": "MainAgent",
            "system_prompt": None,
            "custom_instructions": None,
        },
        clear_none_keys={"system_prompt"},
    )

    assert result is existing
    assert existing.system_prompt is None
    assert existing.custom_instructions == "tenant note"
    assert session.commit_count == 1


@pytest.mark.asyncio
async def test_upsert_agent_rejects_non_set_clear_none_keys():
    db = make_postgresql_db()

    with pytest.raises(TypeError, match=r"clear_none_keys must be a set\[str\]"):
        await db.upsert_agent({"name": "MainAgent"}, clear_none_keys="true")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_retire_removed_system_skills_skips_empty_active_skill_ids():
    fake_session = _FakeRetireSystemSkillsSession()
    fake_db = SimpleNamespace(async_session_factory=_FakeSessionFactory(fake_session))

    retired = await _retire_removed_system_skills(fake_db, active_skill_ids=[])

    assert retired == 0
    assert fake_session.execute_calls == []
    assert fake_session.commit_count == 0

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from agentflow_core.catalog.execution_guard import execution_guard, execution_start_guard
from agentflow_core.catalog.execution_locks import relationship_lock_keys, tool_lock_keys
from agentflow_core.database.catalog_locks import acquire_locks


class _Session:
    def __init__(self) -> None:
        self.execute = AsyncMock()
        self.commit = AsyncMock()
        self.rollback = AsyncMock()

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc: object) -> bool:
        return False

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        try:
            yield
        except BaseException:
            await self.rollback()
            raise
        await self.commit()


class _Database:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def async_session_factory(self) -> _Session:
        return self.session


@pytest.mark.asyncio
async def test_execution_guard_locks_validates_and_commits() -> None:
    session = _Session()
    db = _Database(session)
    with (
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=db)),
        patch("agentflow_core.catalog.execution_guard.require_active_agent_tools", AsyncMock()) as tools,
        patch(
            "agentflow_core.catalog.execution_guard.require_active_sub_agent_relationships", AsyncMock()
        ) as relationships,
    ):
        async with execution_guard(
            agent_id="agent",
            tool_names={"z_tool", "a_tool"},
            expected_tool_fingerprints={"a_tool": "a:v1"},
            parent_agent_id="parent",
            child_agent_ids={"child"},
            expected_relationship_fingerprints={"child": "c:v1"},
        ):
            pass

    session.execute.assert_awaited_once()
    lock_keys = session.execute.await_args.args[1]["lock_keys"]
    assert lock_keys == sorted(set(lock_keys))
    assert "agent:parent" not in lock_keys
    assert "agent:child" not in lock_keys
    assert "relationship:parent:child" in lock_keys
    assert tools.await_args.kwargs["session"] is session
    assert relationships.await_args.kwargs["session"] is session
    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execution_guard_commits_authorization_before_execution_fails() -> None:
    session = _Session()
    db = _Database(session)
    with (
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=db)),
        patch("agentflow_core.catalog.execution_guard.require_active_agent_tools", AsyncMock()),
        pytest.raises(RuntimeError, match="side effect failed"),
    ):
        async with execution_guard(agent_id="agent", tool_names={"tool"}):
            raise RuntimeError("side effect failed")

    session.commit.assert_awaited_once()
    session.rollback.assert_not_awaited()


@pytest.mark.asyncio
async def test_execution_start_guard_releases_session_before_child_execution() -> None:
    session_exited = asyncio.Event()

    class _StartSession(_Session):
        async def __aexit__(self, *_exc: object) -> bool:
            session_exited.set()
            return False

    session = _StartSession()
    db = _Database(session)
    relationship_check = AsyncMock()

    with (
        patch("agentflow_core.database.connection.get_database", AsyncMock(return_value=db)),
        patch(
            "agentflow_core.catalog.execution_guard.require_active_sub_agent_relationships",
            relationship_check,
        ),
    ):
        async with execution_start_guard(
            parent_agent_id="parent",
            child_agent_ids={"child"},
            expected_relationship_fingerprints={"child": "c:v1"},
        ):
            assert session_exited.is_set() is True

    relationship_check.assert_awaited_once()
    assert relationship_check.await_args.kwargs["session"] is session
    session.commit.assert_awaited_once()


def test_lock_key_sets_are_sorted_and_deduplicated() -> None:
    assert tool_lock_keys("agent", {"b", "a"}) == ("agent:agent", "tool:a", "tool:b")
    assert relationship_lock_keys("parent", {"child"}) == (
        "agent:child",
        "agent:parent",
        "relationship:parent:child",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lock_keys", "expected_keys", "expected_queries"),
    [
        ([], [], 0),
        (["tool:singleton"], ["tool:singleton"], 1),
        (["tool:z", "tool:a", "tool:z", "tool:a"], ["tool:a", "tool:z"], 1),
    ],
)
async def test_acquire_locks_batches_sorted_unique_keys(
    lock_keys: list[str],
    expected_keys: list[str],
    expected_queries: int,
) -> None:
    session = _Session()

    await acquire_locks(session, lock_keys)

    assert session.execute.await_count == expected_queries
    if expected_queries:
        statement, parameters = session.execute.await_args.args
        sql = str(statement)
        assert "FROM unnest(CAST(:lock_keys AS text[]))" in sql
        assert "ORDER BY ordered_locks.lock_key" in sql
        assert parameters == {"lock_keys": expected_keys}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"tool_names": {"tool"}}, "agent_id is required"),
        ({"child_agent_ids": {"child"}}, "parent_agent_id is required"),
    ],
)
async def test_execution_guard_rejects_resources_without_owner_ids(kwargs: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        async with execution_guard(**kwargs):
            pass

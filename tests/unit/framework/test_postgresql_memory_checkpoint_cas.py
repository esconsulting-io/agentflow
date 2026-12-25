from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.job_control.conversation_root_turn_service import memory_checkpoint_store
from agentflow_core.database.postgresql import PostgreSQLSessionPool


class _Result:
    def first(self) -> None:
        return None


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __aenter__(self) -> "_Session":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        return None

    async def execute(self, stmt: Any, params: dict[str, Any]) -> _Result:
        self.calls.append((str(stmt), params))
        return _Result()

    async def commit(self) -> None:
        return None

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[None]:
        """``AsyncSession.begin()``: commit on a clean exit; a raise skips the commit (rollback)."""
        yield
        await self.commit()


class _SessionFactory:
    def __init__(self, session: _Session) -> None:
        self.session = session

    def __call__(self) -> _Session:
        return self.session


def _db_with_session(session: _Session) -> PostgreSQLSessionPool:
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string="postgresql://test"))
    db._async_session_factory = _SessionFactory(session)  # type: ignore[assignment]
    return db


async def test_root_checkpoint_cas_none_expects_missing_checkpoint() -> None:
    session = _Session()
    db = _db_with_session(session)

    updated = await memory_checkpoint_store(db).compare_and_set_memory_checkpoint(
        conversation_id="conv_1",
        checkpoint={"updated_at": "new"},
        expected_updated_at=None,
    )

    assert updated is False
    sql, params = session.calls[0]
    normalized_sql = " ".join(sql.split())
    assert params["expected_updated_at"] is None
    assert (
        "COALESCE( jsonb_typeof( COALESCE(extra_metadata::jsonb, '{}'::jsonb) "
        "-> 'llm_memory_checkpoint' ), 'null' ) = 'null'"
    ) in normalized_sql
    assert "CAST(:expected_updated_at AS text) IS NOT NULL" in normalized_sql


async def test_scoped_checkpoint_cas_none_expects_missing_scoped_checkpoint() -> None:
    session = _Session()
    db = _db_with_session(session)

    updated = await memory_checkpoint_store(db).compare_and_set_scoped_memory_checkpoint(
        conversation_id="conv_1",
        scope_key="scope_1",
        checkpoint={"updated_at": "new"},
        expected_updated_at=None,
    )

    assert updated is False
    sql, params = session.calls[0]
    normalized_sql = " ".join(sql.split())
    assert params["expected_updated_at"] is None
    assert params["scope_key"] == "scope_1"
    assert (
        "COALESCE( jsonb_typeof( COALESCE( extra_metadata::jsonb -> 'llm_scoped_memory_checkpoints', "
        "'{}'::jsonb ) -> CAST(:scope_key AS text) ), 'null' ) = 'null'"
    ) in normalized_sql
    assert "CAST(:expected_updated_at AS text) IS NOT NULL" in normalized_sql

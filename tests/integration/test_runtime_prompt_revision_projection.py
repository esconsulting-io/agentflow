"""Runtime never transfers revision history; administrative reads preserve it."""

import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.migration_models import PromptBlock
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.prompts import db_blocks


async def test_runtime_prompt_reads_omit_history_preserving_current_body(
    requires_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    assert db.engine is not None
    name = f"revision_{uuid.uuid4().hex}"
    body = "Current executable instructions."
    previous = {"body": "Old instructions. " * 4096, "enabled": False}
    statements: list[str] = []

    async def get_database():
        return db

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT") and "prompt_blocks" in statement:
            statements.append(statement)

    monkeypatch.setattr(db_blocks, "get_database", get_database)
    try:
        async with db.async_session_factory() as session:
            session.add(PromptBlock(name=name, body=body, previous=previous))
            await session.commit()
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        first = await db_blocks.load_db_prompt_blocks(include_unavailable=True)
        second = await db_blocks.load_db_prompt_blocks(include_unavailable=True)
        assert first == second
        runtime_row = next(row for row in first if row.name == name)
        assert runtime_row.body == body
        assert runtime_row.previous is None
        # Every runtime load reads the committed rows; nothing is served from a cross-request cache.
        assert len(statements) == 2
        assert all("prompt_blocks.previous" not in statement.split("FROM")[0] for statement in statements)
        assert db.engine.pool.checkedout() == 0
        detail = await PromptStore(db).get_prompt_block(name)
        listed = next(row for row in await PromptStore(db).list_prompt_blocks() if row.name == name)
        assert detail is not None
        assert detail.body == listed.body == body
        assert detail.previous == listed.previous == previous
    finally:
        if sa.event.contains(db.engine.sync_engine, "before_cursor_execute", capture):
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name == name))
            await session.commit()
        await db.close()

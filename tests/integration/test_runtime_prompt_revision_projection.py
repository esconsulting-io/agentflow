"""Runtime never transfers revision history; administrative reads preserve it."""

import uuid

import pytest
import sqlalchemy as sa

from framework.database.base import DatabaseConfig
from framework.database.migration_models import PromptBlock
from framework.database.postgresql import PostgreSQLDatabase
from framework.prompts import db_blocks
from framework.utils.shared_cache import SharedCache


@pytest.mark.asyncio
async def test_runtime_prompt_cold_and_cached_reads_omit_history_preserving_current_body(
    requires_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = PostgreSQLDatabase(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    assert db.engine is not None
    name = f"revision_{uuid.uuid4().hex}"
    body = "Current executable instructions."
    previous = {"body": "Old instructions. " * 4096, "enabled": False}
    cache = SharedCache(cache_name=name, ttl_sec=60)
    tenant = name
    statements: list[str] = []

    async def get_database():
        return db

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT") and "prompt_blocks" in statement:
            statements.append(statement)

    monkeypatch.setattr(db_blocks, "get_database", get_database)
    monkeypatch.setattr(db_blocks, "get_current_tenant", lambda: tenant)
    monkeypatch.setattr(db_blocks, "_db_prompt_block_rows_cache", cache)
    try:
        async with db.async_session_factory() as session:
            session.add(PromptBlock(name=name, body=body, previous=previous))
            await session.commit()
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        cold = await db_blocks.load_db_prompt_blocks(include_disabled=True)
        warm = await db_blocks.load_db_prompt_blocks(include_disabled=True)
        assert cold == warm
        runtime_row = next(row for row in cold if row["name"] == name)
        assert runtime_row["body"] == runtime_row["content"] == body
        assert "previous" not in runtime_row
        cached = await cache.get(f"{tenant}:active")
        assert next(row for row in cached if row["name"] == name) == runtime_row
        assert len(statements) == 1
        assert "prompt_blocks.previous" not in statements[0].split("FROM")[0]
        assert db.engine.pool.checkedout() == 0
        detail = await db.get_prompt_block(name)
        listed = next(row for row in await db.list_prompt_blocks() if row.name == name)
        assert detail is not None
        assert detail.body == listed.body == body
        assert detail.previous == listed.previous == previous
    finally:
        if sa.event.contains(db.engine.sync_engine, "before_cursor_execute", capture):
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        await cache.delete(f"{tenant}:active")
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name == name))
            await session.commit()
        await db.close()

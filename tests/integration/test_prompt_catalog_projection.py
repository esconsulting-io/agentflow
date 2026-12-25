"""Catalog reads omit current prompt text while detail/runtime reads retain it."""

import json
import uuid

import pytest
import sqlalchemy as sa

import agentflow_core.app.endpoints.prompt_blocks as endpoint
from agentflow_core.database.base import DatabaseConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptStore
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


async def test_prompt_catalog_projects_metadata_without_losing_detail_or_revision_snapshot(
    requires_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = PostgreSQLSessionPool(DatabaseConfig(database_type="postgresql", connection_string=requires_database))
    await db.initialize()
    assert db.engine is not None
    name = f"catalog_{uuid.uuid4().hex}"
    body = "Detailed tenant guidance. " * 4096
    previous = {"body": "Previous tenant guidance.", "available": True}
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.startswith("SELECT"):
            statements.append(statement)

    try:
        await PromptStore(db).create_prompt_block(
            name=name,
            description="Catalog guidance",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=["guidance"],
            order=5,
            ttl=None,
            agents=[],
            body=body,
            available=True,
            created_by_user_id=None,
        )
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text("UPDATE prompt_blocks SET previous = CAST(:previous AS jsonb) WHERE name = :name"),
                {"name": name, "previous": json.dumps(previous)},
            )
            await session.commit()

        async def get_database():
            return db

        monkeypatch.setattr(endpoint, "get_database", get_database)
        sa.event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
        principal = authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|catalog-reader"),
            tenant_name="catalog-test",
            token_scopes=["agentflow:admin"],
        )
        result = await endpoint.list_prompt_blocks(principal)
        listed = next(block for block in result if block.name == name)
        assert listed.id == name
        assert listed.description == "Catalog guidance"
        assert "body" not in listed.model_dump()
        assert len(statements) == 1
        assert "prompt_blocks.body" not in statements[0].split("FROM")[0]
        statements.clear()
        detail = await PromptStore(db).get_prompt_block(name)
        runtime = next(block for block in await PromptStore(db).list_prompt_blocks() if block.name == name)
        assert detail is not None and detail.body == runtime.body == body
        assert detail.previous == runtime.previous == previous
    finally:
        if sa.event.contains(db.engine.sync_engine, "before_cursor_execute", capture):
            sa.event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
        async with db.async_session_factory() as session:
            await session.execute(sa.text("DELETE FROM prompt_blocks WHERE name = :name"), {"name": name})
            await session.commit()
        await db.close()

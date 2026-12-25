"""Persisted scope ceilings survive caching and protect referenced blocks."""

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.context.tool_context import current_auth_principal
from agentflow_core.database.base import PromptBlockReferenced
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Agent, PromptBlock, PromptConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.prompts import db_blocks
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_scope_survives_database_reads_and_delete_rechecks_references(monkeypatch):
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    global_name = f"global_{suffix}"
    block_name, agent_id = f"scope_{suffix}", f"scope_agent_{suffix}"
    owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    token = current_auth_principal.set(None)
    statements = []

    async def get_database():
        return database

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    monkeypatch.setattr(db_blocks, "get_database", get_database)
    try:
        await AgentCatalogStore(database).create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
        row = await PromptStore(database).create_prompt_block(
            name=block_name,
            description="HQ guidance",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=[],
            order=None,
            ttl=None,
            agents=[],
            body="Private HQ instructions",
            available=True,
            created_by_user_id=None,
            owner_scope=owner,
        )
        assert row.owner_scope == owner
        global_row = await PromptStore(database).create_prompt_block(
            name=global_name,
            description="Tenant guidance",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=[],
            order=None,
            ttl=None,
            agents=[],
            body="Tenant-wide instructions",
            available=True,
            created_by_user_id=None,
        )
        assert global_row.owner_scope is None
        account = authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|block-scope-test"), tenant_name="contoso"
        ).model_copy(
            update={
                "runtime_provider": "test",
                "runtime_scope_path": (
                    {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                    {"provider": "test", "scopeType": "hq", "scopeId": "hq-a"},
                    {"provider": "test", "scopeType": "account", "scopeId": "account-a"},
                ),
            }
        )
        current_auth_principal.set(account)
        loaded = await db_blocks.load_db_prompt_blocks()
        assert next(block for block in loaded if block.name == block_name).body == "Private HQ instructions"
        sibling = account.model_copy(
            update={
                "runtime_scope_path": (
                    {"provider": "test", "scopeType": "tenant", "scopeId": "tenant"},
                    {"provider": "test", "scopeType": "hq", "scopeId": "hq-b"},
                )
            }
        )
        current_auth_principal.set(sibling)
        visible = await db_blocks.load_db_prompt_blocks()
        assert block_name not in {block.name for block in visible}
        assert next(block for block in visible if block.name == global_name).body == "Tenant-wide instructions"
        async with database.async_session_factory() as session:
            session.add(PromptConfig(agent_id=agent_id, user_id=None, block_ids=[block_name]))
            await session.commit()
        account_owner = {"provider": "test", "scope_type": "account", "scope_id": "account-a"}
        await PromptStore(database).publish_tenant_prompt_config(
            agent_id=agent_id,
            agent_name=agent_id,
            block_ids=[block_name],
            actor_user_id=canonical_test_user_id("auth0|block-scope-test"),
            expected_revision=1,
            db_backed_block_ids=[block_name],
            block_mutations=[
                {
                    "action": "upsert",
                    "block_id": block_name,
                    "expected_revision": 1,
                    "owner_scope": account_owner,
                    "description": "Agent copy",
                    "message": "system",
                    "type": "static",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": [],
                    "order": None,
                    "ttl": None,
                    "body": "Agent instructions",
                    "available": True,
                }
            ],
        )
        shared = await PromptStore(database).get_prompt_block(block_name)
        assert (shared.body, shared.owner_scope, shared.revision) == ("Private HQ instructions", owner, 1)
        copy = await PromptStore(database).get_prompt_block(block_name, owner_agent_id=agent_id)
        assert (copy.body, copy.owner_scope) == ("Agent instructions", account_owner)
        sa.event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
        _, usage = await PromptStore(database).read_prompt_block_impact(block_name, authorize=lambda _block: None)
        assert usage == [{"id": agent_id, "name": agent_id, "has_override": True}]
        assert len(statements) == 2
        with pytest.raises(PromptBlockReferenced) as referenced:
            await PromptStore(database).delete_prompt_block(block_name, expected_revision=1)
        assert referenced.value.agent_ids == [agent_id]
        assert (await PromptStore(database).get_prompt_block(block_name)).body == "Private HQ instructions"
        async with database.async_session_factory() as session:
            await session.execute(sa.update(PromptConfig).where(PromptConfig.agent_id == agent_id).values(block_ids=[]))
            await session.commit()
        _, usage = await PromptStore(database).read_prompt_block_impact(
            block_name, owner_agent_id=agent_id, authorize=lambda _block: None
        )
        assert usage == []
        assert await PromptStore(database).delete_prompt_block(block_name, owner_agent_id=agent_id, expected_revision=1)
        assert (await PromptStore(database).get_prompt_block(block_name)).body == "Private HQ instructions"
        assert await PromptStore(database).get_prompt_block(block_name, owner_agent_id=agent_id) is None

    finally:
        current_auth_principal.reset(token)
        if sa.event.contains(database.engine.sync_engine, "before_cursor_execute", capture):
            sa.event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
        async with database.async_session_factory() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name.in_([block_name, global_name])))
            await session.commit()
        await database.close()


async def test_deleted_block_is_hidden_from_readers_and_recreating_it_is_live(_legacy_lifecycle_database, monkeypatch):
    """Fails when a block deleted through ``archived_at`` still reaches a reader (get, list, impact, owner scope,
    prompt preparation) or an update, when the legacy ``is_active`` stops following ``archived_at``, or when creating
    the same name again does not yield a live row (CQ-093)."""
    from agentflow_core.database.catalog_origins import read_active_prompt_block_owner_scope

    database = _legacy_lifecycle_database
    name = f"archived_{uuid4().hex}"
    token = current_auth_principal.set(None)

    async def get_database():
        return database

    async def create(body: str):
        return await PromptStore(database).create_prompt_block(
            name=name,
            description="Archived guidance",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=[],
            order=None,
            ttl=None,
            agents=[],
            body=body,
            available=True,
            created_by_user_id=None,
        )

    async def readers() -> tuple[str | None, set[str], str | None, set[str], bool]:
        block, _usage = await PromptStore(database).read_prompt_block_impact(name, authorize=lambda _block: None)
        async with database.async_session_factory() as session:
            owner_scope = await read_active_prompt_block_owner_scope(session, name, None)
        got = await PromptStore(database).get_prompt_block(name)
        return (
            got.body if got is not None else None,
            {
                row.body or ""
                for row in await PromptStore(database).list_prompt_blocks(include_all_owned=True)
                if row.name == name
            },
            block.body if block is not None else None,
            {row.body or "" for row in await db_blocks.load_db_prompt_blocks() if row.name == name},
            owner_scope is not None,
        )

    async def stored() -> list[tuple[bool, bool]]:
        async with database.async_session_factory() as session:
            rows = await session.execute(
                sa.select(PromptBlock.archived_at.is_(None), sa.column("is_active"))
                .where(PromptBlock.name == name)
                .order_by(PromptBlock.created_at)
            )
            return [tuple(row) for row in rows]

    monkeypatch.setattr(db_blocks, "get_database", get_database)
    try:
        await create("First body")
        assert await readers() == ("First body", {"First body"}, "First body", {"First body"}, True)
        assert await PromptStore(database).delete_prompt_block(name, expected_revision=1)

        assert await readers() == (None, set(), None, set(), False)
        assert await PromptStore(database).update_prompt_block(name, {"body": "Edited"}, expected_revision=1) is None
        assert await stored() == [(False, False)]

        await create("Second body")
        assert await readers() == ("Second body", {"Second body"}, "Second body", {"Second body"}, True)
        assert await stored() == [(False, False), (True, True)]
    finally:
        current_auth_principal.reset(token)
        async with database.async_session_factory() as session:
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name == name))
            await session.commit()

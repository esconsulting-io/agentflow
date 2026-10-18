"""Persisted scope ceilings survive caching and protect referenced blocks."""

import os
from uuid import uuid4

import pytest
import sqlalchemy as sa

from framework.context.tool_context import current_auth_principal
from framework.database.base import PromptBlockReferenced
from framework.database.connection import parse_database_url
from framework.database.migration_models import Agent, PromptBlock, PromptConfig
from framework.database.postgresql import PostgreSQLDatabase
from framework.models.agent_models import AgentConfig
from framework.prompts import db_blocks
from framework.utils.shared_cache import SharedCache
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_scope_survives_database_and_cached_reads_and_delete_rechecks_references(monkeypatch):
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    global_name = f"global_{suffix}"
    block_name, agent_id = f"scope_{suffix}", f"scope_agent_{suffix}"
    owner = {"provider": "test", "scope_type": "hq", "scope_id": "hq-a"}
    cache = SharedCache(cache_name=block_name, ttl_sec=60)
    token = current_auth_principal.set(None)
    statements = []

    async def get_database():
        return database

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    monkeypatch.setattr(db_blocks, "get_database", get_database)
    monkeypatch.setattr(db_blocks, "get_current_tenant", lambda: block_name)
    monkeypatch.setattr(db_blocks, "_db_prompt_block_rows_cache", cache)
    try:
        await database.create_agent(AgentConfig(id=agent_id, name=agent_id, is_system_agent=False))
        row = await database.create_prompt_block(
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
            enabled=True,
            created_by_user_id=None,
            owner_scope=owner,
        )
        assert row.owner_scope == owner
        global_row = await database.create_prompt_block(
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
            enabled=True,
            created_by_user_id=None,
        )
        assert global_row.owner_scope is None
        account = authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|block-scope-test"), tenant_name="syncly"
        ).model_copy(
            update={
                "runtime_scope_path": (
                    {"provider": "test", "scopeType": "hq", "scopeId": "hq-a"},
                    {"provider": "test", "scopeType": "account", "scopeId": "account-a"},
                )
            }
        )
        current_auth_principal.set(account)
        loaded = await db_blocks.load_db_prompt_blocks()
        assert next(block for block in loaded if block["name"] == block_name)["body"] == "Private HQ instructions"
        sibling = account.model_copy(
            update={"runtime_scope_path": ({"provider": "test", "scopeType": "hq", "scopeId": "hq-b"},)}
        )
        current_auth_principal.set(sibling)
        visible = await db_blocks.load_db_prompt_blocks()
        assert block_name not in {block["name"] for block in visible}
        assert next(block for block in visible if block["name"] == global_name)["body"] == "Tenant-wide instructions"
        # An older worker can populate the shared cache without ownership fields.
        # Such rows must be treated as stale, never as tenant-wide grants.
        cached = await cache.get(f"{block_name}:active")
        await cache.set(
            f"{block_name}:active",
            [{key: value for key, value in block.items() if key != "owner_scope"} for block in cached],
        )
        fresh_names = {block["name"] for block in await db_blocks.load_db_prompt_blocks()}
        assert block_name not in fresh_names
        assert global_name in fresh_names
        async with database.async_session_factory() as session:
            session.add(PromptConfig(agent_id=agent_id, user_id=None, block_ids=[block_name]))
            await session.commit()
        account_owner = {"provider": "test", "scope_type": "account", "scope_id": "account-a"}
        await database.publish_tenant_prompt_config(
            agent_id=agent_id,
            agent_name=agent_id,
            block_ids=[block_name],
            custom_instructions=None,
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
                    "enabled": True,
                }
            ],
        )
        shared = await database.get_prompt_block(block_name)
        assert (shared.body, shared.owner_scope, shared.revision) == ("Private HQ instructions", owner, 1)
        copy = await database.get_prompt_block(block_name, owner_agent_id=agent_id)
        assert (copy.body, copy.owner_scope) == ("Agent instructions", account_owner)
        sa.event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
        usage = await database.get_prompt_block_usage(block_name)
        assert usage == [{"id": agent_id, "name": agent_id, "has_override": True}]
        assert len(statements) == 1
        with pytest.raises(PromptBlockReferenced) as referenced:
            await database.delete_prompt_block(block_name, expected_revision=1)
        assert referenced.value.agent_ids == [agent_id]
        assert (await database.get_prompt_block(block_name)).body == "Private HQ instructions"
        async with database.async_session_factory() as session:
            await session.execute(sa.update(PromptConfig).where(PromptConfig.agent_id == agent_id).values(block_ids=[]))
            await session.commit()
        assert await database.get_prompt_block_usage(block_name, owner_agent_id=agent_id) == []
        assert await database.delete_prompt_block(block_name, owner_agent_id=agent_id, expected_revision=1)
        assert (await database.get_prompt_block(block_name)).body == "Private HQ instructions"
        assert await database.get_prompt_block(block_name, owner_agent_id=agent_id) is None

    finally:
        current_auth_principal.reset(token)
        if sa.event.contains(database.engine.sync_engine, "before_cursor_execute", capture):
            sa.event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
        await cache.delete(f"{block_name}:active")
        async with database.async_session_factory() as session:
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.execute(sa.delete(PromptBlock).where(PromptBlock.name.in_([block_name, global_name])))
            await session.commit()
        await database.close()

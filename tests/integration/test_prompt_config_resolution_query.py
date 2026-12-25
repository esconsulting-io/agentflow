from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import delete, event

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.migration_models import Agent, PromptConfig
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.models.agent_models import AgentConfig
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def test_prompt_config_defaults_and_user_overrides_use_one_select() -> None:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    suffix = uuid4().hex
    agent_ids = [f"prompt-config-query-a-{suffix}", f"prompt-config-query-b-{suffix}"]
    target_user_id = canonical_test_user_id(f"auth0|prompt-config-target-{suffix}")
    other_user_id = canonical_test_user_id(f"auth0|prompt-config-other-{suffix}")
    prompt_config_selects = 0
    listener_registered = False

    def count_prompt_config_selects(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        nonlocal prompt_config_selects
        if statement.lstrip().upper().startswith("SELECT") and "prompt_configs" in statement:
            prompt_config_selects += 1

    try:
        for index, agent_id in enumerate(agent_ids):
            await AgentCatalogStore(database).create_agent(
                AgentConfig(
                    id=agent_id,
                    name=f"Prompt Config Query {index} {suffix}",
                    description="temporary prompt-config query integration agent",
                    is_system_agent=False,
                )
            )
        async with database.async_session_factory() as session:
            session.add_all(
                [
                    PromptConfig(
                        agent_id=agent_ids[0],
                        user_id=None,
                        block_ids=["default-a"],
                        configuration_source="system_default",
                    ),
                    PromptConfig(
                        agent_id=agent_ids[1],
                        user_id=None,
                        block_ids=["default-b"],
                        configuration_source="system_default",
                    ),
                    PromptConfig(
                        agent_id=agent_ids[0],
                        user_id=target_user_id,
                        block_ids=["target-override"],
                        configuration_source="user_override",
                    ),
                    PromptConfig(
                        agent_id=agent_ids[0],
                        user_id=other_user_id,
                        block_ids=["other-override"],
                        configuration_source="user_override",
                    ),
                ]
            )
            await session.commit()

        assert database.engine is not None
        event.listen(database.engine.sync_engine, "before_cursor_execute", count_prompt_config_selects)
        listener_registered = True

        default_rows = await PromptStore(database).list_prompt_configs_with_defaults(None)
        assert all(row.user_id is None for row in default_rows)
        assert prompt_config_selects == 1

        prompt_config_selects = 0
        rows = await PromptStore(database).list_prompt_configs_with_defaults(target_user_id)

        returned_configs = {(row.agent_id, row.user_id, tuple(row.block_ids)) for row in rows}
        assert {
            (agent_ids[0], None, ("default-a",)),
            (agent_ids[1], None, ("default-b",)),
            (agent_ids[0], target_user_id, ("target-override",)),
        } <= returned_configs
        assert all(row.user_id in {None, target_user_id} for row in rows)
        assert prompt_config_selects == 1
    finally:
        if listener_registered and database.engine is not None:
            event.remove(database.engine.sync_engine, "before_cursor_execute", count_prompt_config_selects)
        async with database.async_session_factory() as session:
            await session.execute(delete(Agent).where(Agent.id.in_(agent_ids)))
            await session.commit()
        await database.close()

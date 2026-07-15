"""Real-DB contract test for boot-time legacy prompt materialization.

Prod deploys are push-only with no manual lane to run
``scripts/import_legacy_prompts.py`` against tenants, so
``Application._materialize_legacy_prompts`` reuses the same tested
``PromptAuthorityService.import_legacy`` transition during per-tenant pre-warm.
This drives the real helper against a real tenant database — no mocks of the
service, the registry, or the DB — mirroring
``tests/integration/test_import_legacy_prompts_script.py`` for the bulk script
counterpart.
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from framework.bootstrap.startup import get_application
from framework.context.tool_context import set_tenant_context
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import Agent, PromptBlock
from framework.services.prompt_authority_service import LEGACY_CUSTOM_BLOCK_NAME, LEGACY_SYSTEM_BLOCK_NAME

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL and TENANT required for the real-DB boot materialization test",
    ),
]


async def _owned_blocks(session, agent_id: str, name: str) -> list[PromptBlock]:
    return list(
        (
            await session.execute(
                select(PromptBlock).where(
                    PromptBlock.owner_agent_id == agent_id,
                    PromptBlock.name == name,
                )
            )
        )
        .scalars()
        .all()
    )


@pytest.mark.asyncio
async def test_materialize_legacy_prompts_flips_agents_and_is_idempotent() -> None:
    tenant = os.environ["TENANT"]
    application = await get_application()

    async with tenant_context(tenant):
        set_tenant_context(tenant)
        db = await get_database()
        suffix = uuid4().hex
        sys_agent_id = f"boot-materialize-sys-{suffix}"
        custom_agent_id = f"boot-materialize-custom-{suffix}"
        agent_ids = (sys_agent_id, custom_agent_id)

        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(
                        id=sys_agent_id,
                        name=f"BootMaterializeSys{suffix}",
                        is_system_agent=False,
                        prompt_authority="legacy",
                        system_prompt="You are the boot materialization probe.",
                    ),
                    Agent(
                        id=custom_agent_id,
                        name=f"BootMaterializeCustom{suffix}",
                        is_system_agent=False,
                        prompt_authority="legacy",
                        custom_instructions="Answer in one sentence.",
                    ),
                ]
            )
            await session.commit()

        try:
            # Mirror the real pre-warm flow: bind the tenant DB and registry onto
            # the application instance before invoking the boot hook directly.
            application.db = db
            application.registry._bootstrapped_tenants.add(tenant)
            await application.registry.initialize()

            await application._materialize_legacy_prompts(tenant)

            async with db.async_session_factory() as session:
                flipped_sys = await session.get(Agent, sys_agent_id)
                assert flipped_sys.prompt_authority == "blocks"
                assert flipped_sys.system_prompt is None
                assert flipped_sys.custom_instructions is None

                flipped_custom = await session.get(Agent, custom_agent_id)
                assert flipped_custom.prompt_authority == "blocks"
                assert flipped_custom.custom_instructions is None

                sys_blocks = await _owned_blocks(session, sys_agent_id, LEGACY_SYSTEM_BLOCK_NAME)
                assert len(sys_blocks) == 1
                assert sys_blocks[0].body == "You are the boot materialization probe."

                custom_blocks = await _owned_blocks(session, custom_agent_id, LEGACY_CUSTOM_BLOCK_NAME)
                assert len(custom_blocks) == 1
                assert custom_blocks[0].body == "Answer in one sentence."

            # Idempotent: both agents are now on blocks authority, so a second
            # boot's materialization query selects nothing for them and must not
            # error or create duplicate blocks.
            await application._materialize_legacy_prompts(tenant)

            async with db.async_session_factory() as session:
                assert (await session.get(Agent, sys_agent_id)).prompt_authority == "blocks"
                assert (await session.get(Agent, custom_agent_id)).prompt_authority == "blocks"
                assert len(await _owned_blocks(session, sys_agent_id, LEGACY_SYSTEM_BLOCK_NAME)) == 1
                assert len(await _owned_blocks(session, custom_agent_id, LEGACY_CUSTOM_BLOCK_NAME)) == 1
        finally:
            async with db.async_session_factory() as session:
                await session.execute(
                    text("DELETE FROM prompt_legacy_dispositions WHERE agent_id = ANY(:ids)"),
                    {"ids": list(agent_ids)},
                )
                await session.execute(
                    text("DELETE FROM prompt_configs WHERE agent_id = ANY(:ids)"),
                    {"ids": list(agent_ids)},
                )
                await session.execute(
                    text("DELETE FROM prompt_blocks WHERE owner_agent_id = ANY(:ids)"),
                    {"ids": list(agent_ids)},
                )
                await session.execute(
                    text("DELETE FROM agents WHERE id = ANY(:ids)"),
                    {"ids": list(agent_ids)},
                )
                await session.commit()

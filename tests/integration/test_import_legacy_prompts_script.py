"""Real-DB contract test for the ``import_legacy_prompts`` bulk runner.

Runs the actual script functions against a bootstrapped tenant database — no
mocks of the service or the DB. It creates two legacy-authority agents (one with
a ``system_prompt``, one with ``custom_instructions``), drives the per-agent
import loop the ``--apply`` path uses, and asserts the tested
``PromptAuthorityService.import_legacy`` materialized real blocks, nulled the
legacy columns, flipped authority, and is idempotent on a second run.
"""

from __future__ import annotations

import os
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from framework.context.tool_context import set_tenant_context
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import Agent, PromptBlock
from framework.services.prompt_authority_service import LEGACY_CUSTOM_BLOCK_NAME, LEGACY_SYSTEM_BLOCK_NAME
from scripts import import_legacy_prompts as script

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL and TENANT required for the real-DB legacy import test",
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
async def test_bulk_runner_materializes_legacy_agents_and_is_idempotent() -> None:
    tenant = os.environ["TENANT"]
    await script._bootstrap_registry()

    async with tenant_context(tenant):
        set_tenant_context(tenant)
        db = await get_database()
        suffix = uuid4().hex
        sys_agent_id = f"legacy-import-sys-{suffix}"
        custom_agent_id = f"legacy-import-custom-{suffix}"
        agent_ids = (sys_agent_id, custom_agent_id)

        async with db.async_session_factory() as session:
            session.add_all(
                [
                    Agent(
                        id=sys_agent_id,
                        name=f"LegacyImportSys{suffix}",
                        is_system_agent=False,
                        prompt_authority="legacy",
                        system_prompt="You are the legacy import probe.",
                    ),
                    Agent(
                        id=custom_agent_id,
                        name=f"LegacyImportCustom{suffix}",
                        is_system_agent=False,
                        prompt_authority="legacy",
                        custom_instructions="Answer in one sentence.",
                    ),
                ]
            )
            await session.commit()

        try:
            # Dry-run enumerates + summarizes without mutating anything.
            assert await script.run(apply=False) == 0
            async with db.async_session_factory() as session:
                assert (await session.get(Agent, sys_agent_id)).prompt_authority == "legacy"

            # Per-agent import (the core --apply loop unit) via the tested service.
            async with db.async_session_factory() as session:
                sys_agent = await session.get(Agent, sys_agent_id)
                custom_agent = await session.get(Agent, custom_agent_id)
            assert await script._import_agent(sys_agent) == "imported"
            assert await script._import_agent(custom_agent) == "imported"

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
                assert sys_blocks[0].body == "You are the legacy import probe."

                custom_blocks = await _owned_blocks(session, custom_agent_id, LEGACY_CUSTOM_BLOCK_NAME)
                assert len(custom_blocks) == 1
                assert custom_blocks[0].body == "Answer in one sentence."

            # Idempotent: a fresh reload is already on blocks authority, so the
            # service no-ops and no second block is created.
            async with db.async_session_factory() as session:
                reloaded_sys = await session.get(Agent, sys_agent_id)
            assert await script._import_agent(reloaded_sys) == "already_blocks"
            async with db.async_session_factory() as session:
                assert len(await _owned_blocks(session, sys_agent_id, LEGACY_SYSTEM_BLOCK_NAME)) == 1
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

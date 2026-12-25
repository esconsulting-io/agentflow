"""Real-DB check: a sub-agent can be created with a customized prompt composition.

Creation applies the composition in the same transaction as the agent row and
guardrail seeding, so a bad composition rolls the whole create back and a valid
one leaves the new agent on a per-agent config row (not read-time defaults).
These exercise the real ``AgentConfigurationService.create_sub_agent`` workflow against a
tenant database — the exact path the create endpoint drives.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.configuration_service import AgentConfigurationService, InvalidPromptCompositionError
from agentflow_core.agents.new_agent_template import PROSPECTIVE_AGENT_NAME as _PROSPECTIVE_AGENT_NAME
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.base import PromptRevisionConflict
from agentflow_core.database.connection import close_database, get_database, set_current_tenant
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.prompts.catalog import default_prompt_block_ids
from agentflow_core.prompts.catalog_projection import load_agent_prompt_block_catalog
from agentflow_core.prompts.db_blocks import load_db_prompt_blocks
from agentflow_core.prompts.prompt_config_service import get_prompt_config_service
from tests.utils.real_data_factory import RealTestDataFactory

# Mirror the CI-running integration suites (see tests/integration/api/
# test_customer_toolkit_endpoints.py): skip only when there is no database at
# all. CI sets DATABASE_URL to the migrated ``contoso`` database and leaves
# TENANT unset, so gating on TENANT silently skipped this suite and left the
# atomic-composition-on-create behavior unverified.
pytestmark = [
    pytest.mark.integration,
]

TENANT = os.getenv("TENANT", "contoso")
TEST_USER_ID = RealTestDataFactory.create_unique_id("prompt-composition-user")
_EMPTY_CREATE_RESOURCES = {
    "tool_ids": [],
    "kb_ids": [],
    "skill_ids": [],
    "artifact_ids": [],
    "guardrail_ids": [],
}


async def _create_parent_agent(db) -> str:
    """Create a real, persisted parent agent to attach the sub-agent under.

    Self-contained per the RealTestDataFactory philosophy (real rows, no fake
    IDs, no dependence on pre-existing tenant data), matching the sibling
    integration suites (tests/integration/test_kb_capability_lifecycle.py,
    tests/integration/test_postgres_integration.py) that persist agents via
    ``AgentCatalogStore.create_agent`` so ``AgentConfigurationService`` can resolve the parent by id.
    """
    agent_id = RealTestDataFactory.create_unique_id("prompt-composition-parent")
    await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=agent_id,
            name=f"Prompt Composition Parent {uuid.uuid4().hex}",
            description="temporary integration-test parent agent",
            created_by_user_id=TEST_USER_ID,
            is_system_agent=False,
        )
    )
    return agent_id


def _removable_block_ids(catalog) -> list[str]:
    return default_prompt_block_ids(catalog, agent_name=_PROSPECTIVE_AGENT_NAME)


async def _prospective_sub_agent_defaults() -> list[str]:
    catalog = await load_agent_prompt_block_catalog(
        _PROSPECTIVE_AGENT_NAME,
        owner_agent_id=None,
        role=ExecutionType.SUB_AGENT.value,
    )
    return _removable_block_ids(catalog)


async def _agent_id_by_name(db, name: str) -> str | None:
    async with db.async_session_factory() as session:
        row = (await session.execute(text("SELECT id FROM agents WHERE name = :n"), {"n": name})).first()
    return row.id if row is not None else None


async def _row_count(db, table: str) -> int:
    """Total rows in a tenant table.

    A rolled-back create generates a random agent id we never learn, so the
    atomicity of guardrail/prompt-config writes is proved by asserting these
    counts are unchanged across the failed create rather than by looking the
    (nonexistent) agent id up.
    """
    async with db.async_session_factory() as session:
        return int((await session.execute(text(f"SELECT COUNT(*) FROM {table}"))).scalar_one())


@pytest.mark.asyncio
async def test_create_without_composition_snapshots_current_defaults() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        defaults = await _prospective_sub_agent_defaults()
        created = await AgentConfigurationService.create_agent(
            user_id=TEST_USER_ID,
            name=f"NoComposition {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            **_EMPTY_CREATE_RESOURCES,
            parent_ids=[parent_id],
        )
        assert await AgentConfigurationService.list_active_parent_ids_by_child([created.id]) == {
            created.id: [parent_id]
        }
        config = await PromptStore(db).get_prompt_config(created.id, None)
        assert config is not None
        assert config.revision == 1
        assert list(config.block_ids) == defaults
        async with db.async_session_factory() as session:
            owned_names = set(
                (
                    await session.execute(
                        text("SELECT name FROM prompt_blocks WHERE owner_agent_id = :agent_id AND archived_at IS NULL"),
                        {"agent_id": created.id},
                    )
                )
                .scalars()
                .all()
            )
        assert set(defaults) <= owned_names
        assert {"instructions", "sub_agent_context"}.isdisjoint(owned_names)
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_with_customized_block_ids_persists_composition() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        defaults = await _prospective_sub_agent_defaults()
        # Reorder two peers and remove one block, matching a real Prompt Builder edit.
        dropped = defaults[-1]
        customized = [defaults[1], defaults[0], *defaults[2:-1]]

        created = await AgentConfigurationService.create_agent(
            user_id=TEST_USER_ID,
            name=f"CustomComposition {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            block_ids=customized,
            **_EMPTY_CREATE_RESOURCES,
            parent_ids=[parent_id],
        )
        config = await PromptStore(db).get_prompt_config(created.id, None)
        assert config is not None
        assert config.revision == 1
        assert list(config.block_ids) == customized
        assert dropped not in config.block_ids
        async with db.async_session_factory() as session:
            owned_names = set(
                (
                    await session.execute(
                        text("SELECT name FROM prompt_blocks WHERE owner_agent_id = :agent_id AND archived_at IS NULL"),
                        {"agent_id": created.id},
                    )
                )
                .scalars()
                .all()
            )
        assert set(customized) <= owned_names
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_with_code_agent_name_and_customized_composition_is_rejected() -> None:
    """A sub-agent name colliding with a registered code agent is rejected at the boundary.

    The Prompt Builder loads defaults from ``block-defaults`` against the *unregistered*
    prospective name, so configurable dynamic blocks appear and the user can customize them.
    But a sub-agent named after a registered code agent renders — at runtime and at create-time
    validation — with ``build_prompt_block_catalog(agent_name=<that name>)``, where
    ``prompt_block_targets_runtime_agent`` scopes configurable dynamic blocks to
    ``not AgentFactory.is_registered(name)`` and therefore drops them. The user's customized
    ``block_ids`` would then be unavailable at render time. Rejecting the name collision up
    front keeps the create-time catalog, the block-defaults catalog, and runtime rendering from
    diverging. This asserts the CUSTOMIZED case (the untouched-defaults case never sends
    ``block_ids`` and so never reaches validation).
    """
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        AgentFactory.ensure_implementations_registered()
        collision_name = "ResearchAgent"
        assert AgentFactory.is_registered(collision_name), "expected ResearchAgent to be a registered code agent"

        # A real customization off the Prompt Builder's defaults (reorder + drop).
        defaults = await _prospective_sub_agent_defaults()
        customized = [block_id for block_id in defaults if block_id != defaults[-1]]

        agents_before = await _row_count(db, "agents")
        configs_before = await _row_count(db, "prompt_configs")
        with pytest.raises(ValueError, match="collides with a built-in agent"):
            await AgentConfigurationService.create_agent(
                user_id=TEST_USER_ID,
                name=collision_name,
                description="temporary integration-test sub-agent",
                block_ids=customized,
                **_EMPTY_CREATE_RESOURCES,
                parent_ids=[parent_id],
            )
        # The guard fires before any write, so nothing persists and no code agent is shadowed.
        assert await _row_count(db, "agents") == agents_before
        assert await _row_count(db, "prompt_configs") == configs_before
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_with_create_mutation_persists_agent_owned_block() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        # ``role`` became a global (all-agents) registered block with the
        # position-gating change, so a tenant "create" mutation for that name
        # is now correctly rejected as a collision; use an unregistered name.
        new_block_id = "tenant_custom_role"
        body = "Integration-test custom role sentinel."
        mutation = {
            "action": "create",
            "block_id": new_block_id,
            "block_type": "static",
            "body": body,
            "description": "integration-test custom role",
            "message": "system",
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
            "available": True,
        }
        # Preview the draft mutation through the same projected catalog used by
        # the frontend, then explicitly select the newly created optional block.
        service = await get_prompt_config_service()
        draft_agent_id = str(uuid.uuid4())
        _, projected_rows = await service.preview_tenant_prompt_state(
            agent_id=draft_agent_id,
            agent_name=_PROSPECTIVE_AGENT_NAME,
            role=ExecutionType.SUB_AGENT.value,
            block_ids=[],
            block_mutations=[mutation],
        )
        projected_catalog = await load_agent_prompt_block_catalog(
            _PROSPECTIVE_AGENT_NAME,
            owner_agent_id=draft_agent_id,
            role=ExecutionType.SUB_AGENT.value,
            rows=projected_rows,
        )
        block_ids = [new_block_id, *_removable_block_ids(projected_catalog)]
        assert new_block_id in block_ids

        created = await AgentConfigurationService.create_agent(
            user_id=TEST_USER_ID,
            name=f"MutationComposition {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            block_ids=block_ids,
            block_mutations=[mutation],
            **_EMPTY_CREATE_RESOURCES,
            parent_ids=[parent_id],
        )
        config = await PromptStore(db).get_prompt_config(created.id, None)
        assert config is not None
        assert new_block_id in config.block_ids
        prompt_block_rows = await load_db_prompt_blocks(
            created.name,
            owner_agent_id=created.id,
            include_unavailable=True,
        )
        assert [row.body for row in prompt_block_rows if row.name == new_block_id] == [body]
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_atomic_publish_rejects_shared_block_targeted_to_another_agent() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        created = await AgentConfigurationService.create_agent(
            user_id=TEST_USER_ID,
            name=f"TargetIsolation {uuid.uuid4().hex}",
            description="temporary integration-test sub-agent",
            **_EMPTY_CREATE_RESOURCES,
            parent_ids=[parent_id],
        )
        foreign_block = f"main_only_{uuid.uuid4().hex}"
        await PromptStore(db).create_prompt_block(
            name=foreign_block,
            description="MainAgent-only integration block",
            message="system",
            block_type="static",
            mode="cached",
            scope="conversation",
            tags=[],
            order=None,
            ttl=None,
            agents=["MainAgent"],
            body="Must not reach a user-created agent.",
            available=True,
            created_by_user_id=TEST_USER_ID,
        )
        before = await PromptStore(db).get_prompt_config(created.id, None)
        assert before is not None

        with pytest.raises(PromptRevisionConflict, match=foreign_block):
            await PromptStore(db).publish_tenant_prompt_config(
                agent_id=created.id,
                agent_name=created.name,
                block_ids=[*before.block_ids, foreign_block],
                actor_user_id=TEST_USER_ID,
                expected_revision=before.revision,
                block_mutations=[],
                db_backed_block_ids=[foreign_block],
            )

        after = await PromptStore(db).get_prompt_config(created.id, None)
        assert after is not None
        assert (after.revision, after.block_ids) == (before.revision, before.block_ids)
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_with_unknown_block_id_rolls_back_atomically() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        name = f"UnknownBlock {uuid.uuid4().hex}"
        relationships_before = await _row_count(db, "agent_subagents")
        guardrails_before = await _row_count(db, "agent_guardrails")
        configs_before = await _row_count(db, "prompt_configs")
        with pytest.raises(InvalidPromptCompositionError):
            await AgentConfigurationService.create_agent(
                user_id=TEST_USER_ID,
                name=name,
                description="temporary integration-test sub-agent",
                block_ids=["__does_not_exist__"],
                **_EMPTY_CREATE_RESOURCES,
                parent_ids=[parent_id],
            )
        # The whole create rolled back: no agent row, and none of the in-session
        # writes (guardrail seeding, prompt-config publish) survived.
        assert await _agent_id_by_name(db, name) is None
        assert await _row_count(db, "agent_subagents") == relationships_before
        assert await _row_count(db, "agent_guardrails") == guardrails_before
        assert await _row_count(db, "prompt_configs") == configs_before
    finally:
        await close_database()


@pytest.mark.asyncio
async def test_create_with_update_mutation_rolls_back_atomically() -> None:
    set_current_tenant(TENANT)
    try:
        db = await get_database()
        parent_id = await _create_parent_agent(db)
        name = f"UpdateMutation {uuid.uuid4().hex}"
        guardrails_before = await _row_count(db, "agent_guardrails")
        configs_before = await _row_count(db, "prompt_configs")
        # An update mutation references a block that cannot exist for a
        # brand-new agent; the service must reject it loudly, not coerce it.
        with pytest.raises(InvalidPromptCompositionError):
            await AgentConfigurationService.create_agent(
                user_id=TEST_USER_ID,
                name=name,
                description="temporary integration-test sub-agent",
                block_ids=["communication"],
                block_mutations=[{"action": "update", "block_id": "ghost_block", "expected_revision": 1, "body": "x"}],
                **_EMPTY_CREATE_RESOURCES,
                parent_ids=[parent_id],
            )
        # Guardrail seeding runs in-session before the composition publish, so a
        # composition failure must roll those rows back too — nothing persists.
        assert await _agent_id_by_name(db, name) is None
        assert await _row_count(db, "agent_guardrails") == guardrails_before
        assert await _row_count(db, "prompt_configs") == configs_before
    finally:
        await close_database()

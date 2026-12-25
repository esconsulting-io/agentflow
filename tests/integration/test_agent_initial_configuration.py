"""Creation can retain its exact committed configuration without fingerprinting the receipt itself."""

from uuid import uuid4

import pytest

from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.database.connection import get_database
from tests.fixtures.principals import canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_initial_configuration_is_atomic_excludes_its_receipt_and_is_not_inherited(processing_tenant):
    from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant

    db = await get_database()
    await bootstrap_tenant(db)
    owner = canonical_test_user_id("birth-receipt-owner")
    created = await AgentConfigurationService.create_agent(
        user_id=owner,
        name=f"Initial{uuid4().hex}",
        description="Initial persisted configuration",
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        record_initial_configuration=True,
    )
    db = await get_database()
    stored = await AgentDefinitionStore(db).get_agent(created.id)
    initial = stored.metadata["initial_configuration"]
    assert created.metadata["initial_configuration"] == initial
    configuration = await capture_configuration(created.id, owner)
    assert initial["fingerprint"] == configuration.fingerprint
    assert initial["user_id"] == owner
    copied = await AgentConfigurationService.create_agent(
        user_id=owner,
        name=f"Copy{uuid4().hex}",
        description="A distinct saved identity",
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
        clone_source_agent_id=created.id,
        clone_source_definition=configuration.definition,
        clone_source_user_id=owner,
        block_ids=next(
            row["block_ids"] for row in configuration.definition["prompt_configs"] if row["agent_id"] == created.id
        ),
    )
    assert "initial_configuration" not in copied.metadata
    assert "initial_configuration" not in (await AgentDefinitionStore(db).get_agent(copied.id)).metadata


async def test_initial_configuration_failure_rolls_back_the_agent_and_assignments(processing_tenant):
    from sqlalchemy import event, text

    from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant

    db = await get_database()
    await bootstrap_tenant(db)
    name = f"Uncommitted{uuid4().hex}"

    def refuse_receipt(_conn, _cursor, statement, parameters, _context, _many):
        if statement.startswith("UPDATE agents SET") and "initial_configuration" in str(parameters):
            raise RuntimeError("Receipt storage unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", refuse_receipt)
    try:
        with pytest.raises(RuntimeError, match="Receipt storage unavailable"):
            await AgentConfigurationService.create_agent(
                user_id=canonical_test_user_id("birth-rollback-owner"),
                name=name,
                description="Must roll back",
                parent_ids=[],
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[],
                record_initial_configuration=True,
            )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", refuse_receipt)
    async with db.async_session_factory() as session:
        assert await session.scalar(text("SELECT count(*) FROM agents WHERE name=:name"), {"name": name}) == 0
        # Referential integrity prevents assignment rows surviving the absent agent.

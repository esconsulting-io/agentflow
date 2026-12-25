"""Production-shaped agent/guardrail assignment lifecycles over disposable PostgreSQL."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from agentflow_core.agents import configuration_service as agent_configuration_service
from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from agentflow_core.guardrails.execution import resolve_guardrail_execution_plan
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def _first_active_agent_id(db: object) -> str:
    async with db.async_session_factory() as session:
        return (
            await session.execute(text("SELECT id FROM agents WHERE archived_at IS NULL ORDER BY created_at LIMIT 1"))
        ).scalar_one()


async def _create(db: object, parent_id: str, *, guardrail_ids: list[str]):
    return await AgentConfigurationService.create_agent(
        user_id="guardrail-disposable-test",
        name=f"Guardrail Test {uuid.uuid4().hex}",
        description="disposable guardrail integration agent",
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=guardrail_ids,
        parent_ids=[parent_id],
    )


def _prompt_slugs(plan: object) -> set[str]:
    return {item.slug for item in (*plan.prompt_blocking, *plan.prompt_background)}


async def _instance_rows(db: object, agent_id: str) -> list[tuple[str, bool, str]]:
    async with db.async_session_factory() as session:
        rows = await session.execute(
            text(
                """
                SELECT g.slug, (a.archived_at IS NULL) AS is_active, a.assignment_source
                FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id
                WHERE a.agent_id = :agent_id
                ORDER BY g.slug
                """
            ),
            {"agent_id": agent_id},
        )
        return [(row.slug, row.is_active, row.assignment_source) for row in rows]


@pytest.mark.asyncio
async def test_new_agents_hold_only_listed_guardrails_and_bootstrap_binds_none() -> None:
    async with disposable_guardrail_tenant("assignment") as (tenant, db):
        parent_id = await _first_active_agent_id(db)
        subset_agent = await _create(db, parent_id, guardrail_ids=[PII_GUARDRAIL_ID])
        empty_agent = await _create(db, parent_id, guardrail_ids=[])

        # Exactly the listed guardrail, and no inactive rows for the built-ins that were not listed.
        assert await _instance_rows(db, subset_agent.id) == [(PII_GUARDRAIL_ID, True, "user")]
        assert await _instance_rows(db, empty_agent.id) == []
        assert _prompt_slugs(await resolve_guardrail_execution_plan(subset_agent.id)) == {PII_GUARDRAIL_ID}
        assert _prompt_slugs(await resolve_guardrail_execution_plan(empty_agent.id)) == set()

        # A pre-existing bootstrap-written assignment stays exactly as it is and keeps running.
        adherence = await GuardrailCatalogStore(db).get_db_guardrail(ADHERENCE_GUARDRAIL_ID)
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    """
                    INSERT INTO agent_guardrails (
                        agent_id, guardrail_id, instance_id, policy, model, config, replacement_message, cadence,
                        archived_at, assignment_source
                    )
                    SELECT :agent_id, g.id, gen_random_uuid(), g.policy, g.model, g.config, g.replacement_message,
                           g.cadence, NULL, 'system_default'
                    FROM guardrails g WHERE g.slug = :slug
                    """
                ),
                {"agent_id": empty_agent.id, "slug": ADHERENCE_GUARDRAIL_ID},
            )
            await session.commit()
        existing = await AgentAssignmentStore(db).get_agent_guardrail_instance(empty_agent.id, ADHERENCE_GUARDRAIL_ID)

        await tenant_bootstrap._sync_guardrail_catalog(db, tenant)

        assert await _instance_rows(db, subset_agent.id) == [(PII_GUARDRAIL_ID, True, "user")]
        assert await _instance_rows(db, empty_agent.id) == [(ADHERENCE_GUARDRAIL_ID, True, "system_default")]
        assert (
            await AgentAssignmentStore(db).get_agent_guardrail_instance(empty_agent.id, ADHERENCE_GUARDRAIL_ID)
            == existing
        )
        assert _prompt_slugs(await resolve_guardrail_execution_plan(empty_agent.id)) == {adherence["slug"]}

        assert await GuardrailAssignmentStore(db).unassign_guardrail(subset_agent.id, PII_GUARDRAIL_ID) is True
        assert await GuardrailAssignmentStore(db).unassign_guardrail(subset_agent.id, PII_GUARDRAIL_ID) is False
        assert _prompt_slugs(await resolve_guardrail_execution_plan(subset_agent.id)) == set()


@pytest.mark.asyncio
async def test_invalid_or_unavailable_selection_never_persists_an_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with disposable_guardrail_tenant("selection") as (_tenant, db):
        parent_id = await _first_active_agent_id(db)
        cases = [
            ("unknown", ["not_a_guardrail"], "not found"),
            ("unavailable", [ROOST_OPEN_SAFETY_GUARDRAIL_ID], "is unavailable"),
            ("duplicate", [PII_GUARDRAIL_ID, PII_GUARDRAIL_ID], "duplicate"),
        ]
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE guardrails SET available = false WHERE slug = :slug"),
                {"slug": ROOST_OPEN_SAFETY_GUARDRAIL_ID},
            )
            await session.commit()

        for suffix, selected, message in cases:
            agent_name = f"Guardrail Invalid {suffix} {uuid.uuid4().hex}"
            with pytest.raises(ValueError, match=message):
                await AgentConfigurationService.create_agent(
                    user_id="guardrail-disposable-test",
                    name=agent_name,
                    description="must roll back",
                    tool_ids=[],
                    kb_ids=[],
                    skill_ids=[],
                    artifact_ids=[],
                    guardrail_ids=selected,
                    parent_ids=[parent_id],
                )
            async with db.async_session_factory() as session:
                count = (
                    await session.execute(
                        text("SELECT count(*) FROM agents WHERE name = :name"),
                        {"name": agent_name},
                    )
                ).scalar_one()
            assert count == 0

        unavailable = await GuardrailCatalogStore(db).get_db_guardrail(ROOST_OPEN_SAFETY_GUARDRAIL_ID)
        assert unavailable is not None

        async def _return_unavailable_selection(*_args: object, **_kwargs: object) -> list[str]:
            return [str(unavailable["id"])]

        monkeypatch.setattr(agent_configuration_service, "validate_guardrail_ids", _return_unavailable_selection)
        raced_name = f"Guardrail Invalid Race {uuid.uuid4().hex}"
        with pytest.raises(ValueError, match="unavailable and not already assigned"):
            await AgentConfigurationService.create_agent(
                user_id="guardrail-disposable-test",
                name=raced_name,
                description="must roll back after a validation race",
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[ROOST_OPEN_SAFETY_GUARDRAIL_ID],
                parent_ids=[parent_id],
            )
        async with db.async_session_factory() as session:
            assert (
                await session.execute(
                    text("SELECT count(*) FROM agents WHERE name = :name"),
                    {"name": raced_name},
                )
            ).scalar_one() == 0


@pytest.mark.asyncio
async def test_guardrail_seeding_failure_rolls_back_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with disposable_guardrail_tenant("rollback") as (_tenant, db):
        parent_id = await _first_active_agent_id(db)
        agent_name = f"Guardrail Rollback {uuid.uuid4().hex}"

        async def _fail_seeding(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("simulated guardrail seeding failure")

        monkeypatch.setattr(GuardrailAssignmentStore, "assign_guardrails_in_session", _fail_seeding)
        with pytest.raises(RuntimeError, match="simulated guardrail seeding failure"):
            await AgentConfigurationService.create_agent(
                user_id="guardrail-disposable-test",
                name=agent_name,
                description="must roll back",
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[PII_GUARDRAIL_ID],
                parent_ids=[parent_id],
            )

        async with db.async_session_factory() as session:
            assert (
                await session.execute(
                    text("SELECT count(*) FROM agents WHERE name = :name"),
                    {"name": agent_name},
                )
            ).scalar_one() == 0

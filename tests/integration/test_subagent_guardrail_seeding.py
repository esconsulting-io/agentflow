"""Production-shaped agent/guardrail assignment lifecycles over disposable PostgreSQL."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.execution import resolve_guardrail_execution_plan
from framework.guardrails.seeding import seed_default_guardrails_for_agent
from framework.services import subagent_service
from framework.services.subagent_service import SubAgentService
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _first_active_agent_id(db: object) -> str:
    async with db.async_session_factory() as session:
        return (
            await session.execute(text("SELECT id FROM agents WHERE is_active = true ORDER BY created_at LIMIT 1"))
        ).scalar_one()


async def _create(db: object, parent_id: str, *, guardrail_ids: list[str]):
    return await SubAgentService.create_sub_agent(
        parent_agent_id=parent_id,
        user_id="guardrail-disposable-test",
        name=f"Guardrail Test {uuid.uuid4().hex}",
        description="disposable guardrail integration agent",
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=guardrail_ids,
    )


def _prompt_slugs(plan: object) -> set[str]:
    return {item.slug for item in (*plan.prompt_blocking, *plan.prompt_background)}


@pytest.mark.asyncio
async def test_create_selection_bootstrap_and_detach_reach_runtime() -> None:
    async with disposable_guardrail_tenant("assignment") as (_tenant, db):
        parent_id = await _first_active_agent_id(db)
        subset_agent = await _create(db, parent_id, guardrail_ids=[PII_GUARDRAIL_ID])
        empty_agent = await _create(db, parent_id, guardrail_ids=[])

        subset_plan = await resolve_guardrail_execution_plan(subset_agent.id, is_first_message=True)
        empty_plan = await resolve_guardrail_execution_plan(empty_agent.id, is_first_message=True)
        assert _prompt_slugs(subset_plan) == {PII_GUARDRAIL_ID}
        assert _prompt_slugs(empty_plan) == set()

        async with db.async_session_factory() as session:
            await seed_default_guardrails_for_agent(db, subset_agent.id, session=session)
            await seed_default_guardrails_for_agent(db, empty_agent.id, session=session)
            await session.commit()
        assert _prompt_slugs(await resolve_guardrail_execution_plan(subset_agent.id, is_first_message=True)) == {
            PII_GUARDRAIL_ID
        }
        assert _prompt_slugs(await resolve_guardrail_execution_plan(empty_agent.id, is_first_message=True)) == set()

        adherence = await db.get_db_guardrail(slug=ADHERENCE_GUARDRAIL_ID)
        async with db.async_session_factory() as session:
            opt_out = (
                await session.execute(
                    text(
                        """
                        SELECT is_active, assignment_source
                        FROM agent_guardrails
                        WHERE agent_id = :agent_id
                          AND guardrail_id = CAST(:guardrail_id AS uuid)
                        """
                    ),
                    {"agent_id": subset_agent.id, "guardrail_id": adherence["id"]},
                )
            ).one()
        assert opt_out.is_active is False
        assert opt_out.assignment_source == "user"

        pii = await db.get_db_guardrail(slug=PII_GUARDRAIL_ID)
        assert await db.unassign_guardrail(subset_agent.id, pii["slug"]) is True
        assert await db.unassign_guardrail(subset_agent.id, pii["slug"]) is False
        detached = await resolve_guardrail_execution_plan(subset_agent.id, is_first_message=True)
        assert PII_GUARDRAIL_ID not in _prompt_slugs(detached)


@pytest.mark.asyncio
async def test_invalid_or_hidden_selection_never_persists_an_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with disposable_guardrail_tenant("selection") as (_tenant, db):
        parent_id = await _first_active_agent_id(db)
        cases = [
            ("unknown", ["not_a_guardrail"], "not found"),
            ("hidden", [ROOST_OPEN_SAFETY_GUARDRAIL_ID], "unavailable in the catalog"),
            ("duplicate", [PII_GUARDRAIL_ID, PII_GUARDRAIL_ID], "duplicate"),
        ]
        await db.set_db_guardrail_available_in_catalog(
            ROOST_OPEN_SAFETY_GUARDRAIL_ID,
            False,
            updated_by="guardrail-disposable-test",
        )

        for suffix, selected, message in cases:
            agent_name = f"Guardrail Invalid {suffix} {uuid.uuid4().hex}"
            with pytest.raises(ValueError, match=message):
                await SubAgentService.create_sub_agent(
                    parent_agent_id=parent_id,
                    user_id="guardrail-disposable-test",
                    name=agent_name,
                    description="must roll back",
                    tool_ids=[],
                    kb_ids=[],
                    skill_ids=[],
                    artifact_ids=[],
                    guardrail_ids=selected,
                )
            async with db.async_session_factory() as session:
                count = (
                    await session.execute(
                        text("SELECT count(*) FROM agents WHERE name = :name"),
                        {"name": agent_name},
                    )
                ).scalar_one()
            assert count == 0

        hidden = await db.get_db_guardrail(slug=ROOST_OPEN_SAFETY_GUARDRAIL_ID)
        assert hidden is not None

        async def _return_hidden_selection(*_args: object, **_kwargs: object) -> list[str]:
            return [str(hidden["id"])]

        monkeypatch.setattr(subagent_service, "validate_guardrail_ids", _return_hidden_selection)
        raced_name = f"Guardrail Invalid Race {uuid.uuid4().hex}"
        with pytest.raises(ValueError, match="unavailable in the catalog"):
            await SubAgentService.create_sub_agent(
                parent_agent_id=parent_id,
                user_id="guardrail-disposable-test",
                name=raced_name,
                description="must roll back after a validation race",
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[ROOST_OPEN_SAFETY_GUARDRAIL_ID],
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

        monkeypatch.setattr(db, "assign_guardrail_if_absent_in_session", _fail_seeding)
        with pytest.raises(RuntimeError, match="simulated guardrail seeding failure"):
            await SubAgentService.create_sub_agent(
                parent_agent_id=parent_id,
                user_id="guardrail-disposable-test",
                name=agent_name,
                description="must roll back",
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[],
            )

        async with db.async_session_factory() as session:
            assert (
                await session.execute(
                    text("SELECT count(*) FROM agents WHERE name = :name"),
                    {"name": agent_name},
                )
            ).scalar_one() == 0

"""Production-shaped guardrail settings lifecycle over disposable PostgreSQL."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.bootstrap import tenant_bootstrap
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.guardrails import catalog as guardrail_catalog
from agentflow_core.guardrails.catalog import (
    GuardrailInstanceSettings,
    GuardrailUnavailableError,
    assign_agent_guardrail,
    get_guardrail_setting,
    get_guardrail_settings,
    set_guardrail_setting,
)
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from agentflow_core.guardrails.execution import resolve_guardrail_execution_plan
from tests.fixtures.agent_assignments import update_agent_configuration
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.legacy_lifecycle import legacy_lifecycle_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


@pytest.mark.asyncio
async def test_unavailable_guardrail_suspends_custom_agent_instances_without_rewriting_assignments() -> None:
    async with disposable_guardrail_tenant("tenant-disable") as (_tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Tenant Gate {uuid.uuid4().hex}"})
        unassigned_agent = await AgentDefinitionStore(db).upsert_agent(
            {"name": f"Guardrail Unassigned {uuid.uuid4().hex}"}
        )
        catalog = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
        assert catalog is not None
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        await assign_agent_guardrail(
            agent.id,
            PII_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy=catalog["policy"],
                model=catalog["model"],
                replacement_message="Agent-specific message.",
                config={},
                cadence="first_message",
                check_every_n_messages=1,
                on_violation="correct",
            ),
            updated_by="tenant-disable-test",
        )
        before = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID)
        warm_plan = await resolve_guardrail_execution_plan(agent.id)
        assert PII_GUARDRAIL_ID in {item.slug for item in warm_plan.prompt_background}

        disabled = await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy=catalog["policy"],
            model=catalog["model"],
            replacement_message=catalog["replacement_message"],
            config=catalog["config"],
            cadence=catalog["cadence"],
            check_every_n_messages=1,
            on_violation="correct",
            available=False,
            updated_by="tenant-disable-test",
        )
        assert disabled["available"] is False
        disabled_plan = await resolve_guardrail_execution_plan(agent.id)
        assert PII_GUARDRAIL_ID not in {item.slug for item in disabled_plan.prompt_background}
        assert await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID) == before
        with pytest.raises(GuardrailUnavailableError):
            await assign_agent_guardrail(
                unassigned_agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test"
            )
        await assign_agent_guardrail(
            agent.id,
            PII_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy=catalog["policy"],
                model=catalog["model"],
                replacement_message="Agent-specific message.",
                config={},
                cadence="first_message",
                check_every_n_messages=1,
                on_violation="correct",
            ),
            updated_by="tenant-disable-test",
        )
        edited_while_disabled = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID)
        assert edited_while_disabled is not None
        assert edited_while_disabled["instance_id"] == before["instance_id"]

        # Saving other agent settings must retain the unavailable assignment and its snapshot.
        await update_agent_configuration(db, agent.id, {"description": "Edited while unavailable"})
        await tenant_bootstrap._sync_guardrail_catalog(db, get_current_tenant())
        still_disabled = {item["id"]: item for item in await get_guardrail_settings()}
        assert still_disabled[PII_GUARDRAIL_ID]["available"] is False

        await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy=catalog["policy"],
            model=catalog["model"],
            replacement_message=catalog["replacement_message"],
            config=catalog["config"],
            cadence=catalog["cadence"],
            check_every_n_messages=1,
            on_violation="correct",
            available=True,
            updated_by="tenant-disable-test",
        )
        resumed = await resolve_guardrail_execution_plan(agent.id)
        runtime = next(item for item in resumed.prompt_background if item.slug == PII_GUARDRAIL_ID)
        assert runtime.replacement_message == "Agent-specific message."
        assert runtime.cadence == "first_message"
        after = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID)
        assert after is not None and before is not None
        for field in ("instance_id", "policy", "model", "config", "replacement_message", "cadence", "is_active"):
            assert after[field] == before[field]


@pytest.mark.asyncio
async def test_assignment_committed_by_another_worker_applies_to_the_next_resolve() -> None:
    async with disposable_guardrail_tenant("other-worker") as (_tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Other Worker {uuid.uuid4().hex}"})
        catalog = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
        assert catalog is not None
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        warm_plan = await resolve_guardrail_execution_plan(agent.id)
        assert PII_GUARDRAIL_ID in {item.slug for item in warm_plan.prompt_background}

        # A raw write stands in for another replica: nothing in this process is told about it.
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_guardrails a SET archived_at = now() FROM guardrails g WHERE g.id = "
                    "a.guardrail_id AND a.agent_id = :agent_id AND g.slug = :slug"
                ),
                {"agent_id": agent.id, "slug": PII_GUARDRAIL_ID},
            )
            await session.commit()

        next_plan = await resolve_guardrail_execution_plan(agent.id)
        assert PII_GUARDRAIL_ID not in {item.slug for item in next_plan.prompt_background}


@pytest.mark.asyncio
async def test_catalog_customization_and_hiding_do_not_change_agent_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_probe(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _noop_probe)

    async with disposable_guardrail_tenant("settings") as (_tenant, db):
        settings = {item["id"]: item for item in await get_guardrail_settings()}
        assert set(settings) == {
            PII_GUARDRAIL_ID,
            ADHERENCE_GUARDRAIL_ID,
            ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        }
        default = await get_guardrail_setting(PII_GUARDRAIL_ID)
        assert default["model"] in default["available_models"]
        async with db.async_session_factory() as session:
            agent_id, _guardrail_id = (
                await session.execute(
                    text(
                        """
                        SELECT agent.id, guardrail.id
                        FROM agents AS agent CROSS JOIN guardrails AS guardrail
                        WHERE agent.archived_at IS NULL
                          AND guardrail.slug = :slug
                        ORDER BY agent.created_at
                        LIMIT 1
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).one()
        await assign_agent_guardrail(agent_id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")

        initial_plan = await resolve_guardrail_execution_plan(agent_id)
        initial_runtime = next(item for item in initial_plan.prompt_background if item.slug == PII_GUARDRAIL_ID)
        assert initial_runtime.policy == default["policy"]
        assert initial_runtime.replacement_message == default["replacement_message"]
        assert initial_runtime.cadence == default["cadence"]

        await assign_agent_guardrail(
            agent_id,
            PII_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy="Agent-only policy.",
                replacement_message="Agent-only replacement.",
                model=default["model"],
                config=default["config"],
                cadence="first_message",
                check_every_n_messages=1,
                on_violation="correct",
            ),
            updated_by="guardrail-agent-test",
        )
        agent_custom = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent_id, PII_GUARDRAIL_ID)
        assert agent_custom is not None
        assert agent_custom["policy"] == "Agent-only policy."
        assert agent_custom["replacement_message"] == "Agent-only replacement."
        assert agent_custom["cadence"] == "first_message"

        agent_custom_plan = await resolve_guardrail_execution_plan(agent_id)
        agent_custom_runtime = next(
            item for item in agent_custom_plan.prompt_background if item.slug == PII_GUARDRAIL_ID
        )
        assert agent_custom_runtime.policy == "Agent-only policy."
        assert agent_custom_runtime.replacement_message == "Agent-only replacement."
        assert agent_custom_runtime.cadence == "first_message"

        custom = await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy="Test-only custom policy.",
            replacement_message="Test-only replacement.",
            model=default["model"],
            config=default["config"],
            cadence="first_message",
            check_every_n_messages=1,
            on_violation="correct",
            available=None,
            updated_by="guardrail-disposable-test",
        )
        assert custom["customized"] is True
        assert custom["cadence"] == "first_message"
        assert custom["available"] is True

        unchanged_plan = await resolve_guardrail_execution_plan(agent_id)
        unchanged_runtime = next(item for item in unchanged_plan.prompt_background if item.slug == PII_GUARDRAIL_ID)
        assert unchanged_runtime.policy == "Agent-only policy."
        assert unchanged_runtime.replacement_message == "Agent-only replacement."
        assert unchanged_runtime.cadence == "first_message"

        hidden = await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy=custom["policy"],
            replacement_message=custom["replacement_message"],
            model=custom["model"],
            config=custom["config"],
            cadence=custom["cadence"],
            check_every_n_messages=1,
            on_violation="correct",
            available=False,
            updated_by="guardrail-disposable-test",
        )
        assert hidden["available"] is False
        hidden_plan = await resolve_guardrail_execution_plan(agent_id)
        assert PII_GUARDRAIL_ID not in {item.slug for item in hidden_plan.prompt_background}

        restored = await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy=default["default_policy"],
            replacement_message=default["default_replacement_message"],
            model=default["default_model"],
            config=default["default_config"],
            cadence=default["cadence"],
            check_every_n_messages=1,
            on_violation="correct",
            available=True,
            updated_by="guardrail-disposable-test",
        )
        assert (restored["customized"], restored["available"]) == (False, True)

        default_plan = await resolve_guardrail_execution_plan(agent_id)
        default_runtime = next(item for item in default_plan.prompt_background if item.slug == PII_GUARDRAIL_ID)
        assert default_runtime.policy == "Agent-only policy."
        assert default_runtime.replacement_message == "Agent-only replacement."
        assert default_runtime.cadence == "first_message"

        async with db.async_session_factory() as session:
            persisted = (
                await session.execute(
                    text(
                        """
                        SELECT customized, available, updated_by_user_id
                        FROM guardrails
                        WHERE slug = :slug
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).one()
        assert persisted.customized is False
        assert persisted.available is True
        assert persisted.updated_by_user_id == "guardrail-disposable-test"

        async with db.async_session_factory() as session:
            instance = (
                await session.execute(
                    text(
                        """
                        SELECT a.policy, a.replacement_message, a.cadence, a.updated_by_user_id
                        FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id
                        WHERE a.agent_id = :agent_id AND g.slug = :slug AND a.archived_at IS NULL
                        """
                    ),
                    {"agent_id": agent_id, "slug": PII_GUARDRAIL_ID},
                )
            ).one()
        assert instance.policy == "Agent-only policy."
        assert instance.replacement_message == "Agent-only replacement."
        assert instance.cadence == "first_message"
        assert instance.updated_by_user_id == "guardrail-agent-test"


@pytest.mark.asyncio
async def test_agent_instances_are_isolated_and_reassignment_takes_current_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_probe(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _noop_probe)

    async with disposable_guardrail_tenant("instance-isolation") as (_tenant, db):
        settings = {item["id"]: item for item in await get_guardrail_settings()}
        default = settings[PII_GUARDRAIL_ID]
        guardrail = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
        assert guardrail is not None
        agent_a = (await AgentCatalogStore(db).list_agents(limit=1))[0].id
        agent_b = await AgentConfigurationService.create_agent(
            user_id="guardrail-disposable-test",
            name=f"Guardrail Isolation {uuid.uuid4().hex}",
            description="disposable isolation test agent",
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            parent_ids=[agent_a],
        )
        await assign_agent_guardrail(agent_a, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        await assign_agent_guardrail(agent_b.id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")

        await assign_agent_guardrail(
            agent_a,
            PII_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy="Agent A policy",
                replacement_message="Agent A replacement",
                model=default["model"],
                config=default["config"],
                cadence="first_message",
                check_every_n_messages=1,
                on_violation="correct",
            ),
            updated_by="agent-a-test",
        )
        await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy="New catalog policy",
            replacement_message="New catalog replacement",
            model=default["model"],
            config=default["config"],
            cadence="every_turn",
            check_every_n_messages=1,
            on_violation="correct",
            available=None,
            updated_by="catalog-test",
        )

        agent_c = await AgentConfigurationService.create_agent(
            user_id="guardrail-disposable-test",
            name=f"Guardrail Catalog {uuid.uuid4().hex}",
            description="disposable catalog snapshot test agent",
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[PII_GUARDRAIL_ID],
            parent_ids=[agent_a],
        )

        async def runtime(agent_id: str):
            plan = await resolve_guardrail_execution_plan(agent_id)
            return next(item for item in plan.prompt_background if item.slug == PII_GUARDRAIL_ID)

        runtime_a = await runtime(agent_a)
        runtime_b = await runtime(agent_b.id)
        assert (runtime_a.policy, runtime_a.replacement_message, runtime_a.cadence) == (
            "Agent A policy",
            "Agent A replacement",
            "first_message",
        )
        assert (runtime_b.policy, runtime_b.replacement_message, runtime_b.cadence) == (
            default["policy"],
            default["replacement_message"],
            default["cadence"],
        )

        await assign_agent_guardrail(
            agent_b.id,
            PII_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy="Agent B policy",
                replacement_message="Agent B replacement",
                model=default["model"],
                config=default["config"],
                cadence="first_message",
                check_every_n_messages=1,
                on_violation="correct",
            ),
            updated_by="agent-b-test",
        )
        await GuardrailAssignmentStore(db).unassign_guardrail(agent_b.id, PII_GUARDRAIL_ID)
        assert PII_GUARDRAIL_ID not in {
            row["slug"] for row in await AgentAssignmentStore(db).list_agent_guardrail_instances(agent_b.id)
        }

        await assign_agent_guardrail(agent_b.id, PII_GUARDRAIL_ID, settings=None, updated_by="agent-b-test")
        runtime_b_reassigned = await runtime(agent_b.id)
        assert (
            runtime_b_reassigned.policy,
            runtime_b_reassigned.replacement_message,
            runtime_b_reassigned.cadence,
        ) == ("New catalog policy", "New catalog replacement", "every_turn")

        runtime_c = await runtime(agent_c.id)
        assert (runtime_c.policy, runtime_c.replacement_message, runtime_c.cadence) == (
            "New catalog policy",
            "New catalog replacement",
            "every_turn",
        )

        assert await GuardrailAssignmentStore(db).unassign_guardrail(agent_a, PII_GUARDRAIL_ID) is True
        await assign_agent_guardrail(agent_a, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        reassigned = await runtime(agent_a)
        assert (reassigned.policy, reassigned.replacement_message, reassigned.cadence) == (
            "New catalog policy",
            "New catalog replacement",
            "every_turn",
        )


@pytest.mark.asyncio
async def test_unavailable_guardrail_stops_running_for_agents_that_hold_it() -> None:
    async with disposable_guardrail_tenant("available-gate") as (_tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Available Gate {uuid.uuid4().hex}"})
        catalog = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
        assert catalog is not None
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        assert PII_GUARDRAIL_ID in {
            item.slug for item in (await resolve_guardrail_execution_plan(agent.id)).prompt_background
        }

        await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy=catalog["policy"],
            model=catalog["model"],
            replacement_message=catalog["replacement_message"],
            config=catalog["config"],
            cadence=catalog["cadence"],
            check_every_n_messages=1,
            on_violation="correct",
            available=False,
            updated_by="available-gate-test",
        )
        held = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID)
        assert held is not None and held["is_active"] is True
        unavailable_plan = await resolve_guardrail_execution_plan(agent.id)
        assert PII_GUARDRAIL_ID not in {item.slug for item in unavailable_plan.prompt_background}


@pytest.mark.asyncio
async def test_archived_guardrail_instance_is_hidden_and_reassigning_restores_the_row() -> None:
    """Fails when a guardrail instance removed from an agent (which sets ``archived_at``) still reaches a reader,
    including the runtime instance list the execution plan is built from, when assigning the guardrail again does not
    restore the same row and instance, or when the legacy ``is_active`` stops following ``archived_at`` (CQ-093)."""
    from agentflow_core.catalog.evaluation_config_integrity import configuration_fingerprint

    async with disposable_guardrail_tenant("instance-archive") as (_tenant, db), legacy_lifecycle_schema(db):
        agent_id = (await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Archive {uuid.uuid4().hex}"})).id

        async def readers() -> list[object]:
            plan = await resolve_guardrail_execution_plan(agent_id)
            refs = await AgentAssignmentStore(db).get_agent_refs_by_guardrail([PII_GUARDRAIL_ID])
            instance = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent_id, PII_GUARDRAIL_ID)
            return [
                [row["slug"] for row in await AgentAssignmentStore(db).list_active_agent_guardrails(agent_id)],
                [row["slug"] for row in await AgentAssignmentStore(db).list_agent_guardrail_instances(agent_id)],
                None if instance is None else instance["instance_id"],
                [ref.id for ref in refs[PII_GUARDRAIL_ID]],
                PII_GUARDRAIL_ID in {item.slug for item in plan.prompt_background},
            ]

        async def stored() -> tuple[bool, bool, object, object]:
            async with db.async_session_factory() as session:
                row = (
                    await session.execute(
                        text(
                            "SELECT a.archived_at IS NULL AS live, a.is_active, a.instance_id, a.created_at "
                            "FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id "
                            "WHERE a.agent_id = :agent_id AND g.slug = :slug"
                        ),
                        {"agent_id": agent_id, "slug": PII_GUARDRAIL_ID},
                    )
                ).one()
            return row.live, row.is_active, row.instance_id, row.created_at

        await assign_agent_guardrail(agent_id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        live_flag, legacy, instance_id, created_at = await stored()
        assert (live_flag, legacy) == (True, True)
        live = [[PII_GUARDRAIL_ID], [PII_GUARDRAIL_ID], instance_id, [agent_id], True]
        assert await readers() == live
        fingerprint = await configuration_fingerprint(agent_id, "guardrail-link-reader")

        assert await GuardrailAssignmentStore(db).unassign_guardrail(agent_id, PII_GUARDRAIL_ID) is True
        assert await readers() == [[], [], None, [], False]
        assert await stored() == (False, False, instance_id, created_at)
        assert await configuration_fingerprint(agent_id, "guardrail-link-reader") != fingerprint
        assert await GuardrailAssignmentStore(db).unassign_guardrail(agent_id, PII_GUARDRAIL_ID) is False

        await assign_agent_guardrail(agent_id, PII_GUARDRAIL_ID, settings=None, updated_by="guardrail-test")
        assert await readers() == live
        assert await stored() == (True, True, instance_id, created_at)
        assert await configuration_fingerprint(agent_id, "guardrail-link-reader") == fingerprint

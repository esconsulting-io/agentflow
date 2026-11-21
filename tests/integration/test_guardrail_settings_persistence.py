"""Production-shaped guardrail settings lifecycle over disposable PostgreSQL."""

from __future__ import annotations

import dataclasses
import os
import uuid

import pytest
from sqlalchemy import text

from framework.bootstrap import tenant_bootstrap
from framework.database.connection import get_current_tenant
from framework.guardrails import execution
from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    CITATION_MARKUP_GUARDRAIL_ID,
    EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    PROMPT_INJECTION_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.definitions import load_guardrail_definitions
from framework.guardrails.execution import resolve_guardrail_execution_plan
from framework.services import tenant_config_service
from framework.services.subagent_service import SubAgentService
from framework.services.tenant_config_service import (
    GuardrailInstanceSettings,
    agent_guardrail_instance_payload,
    assign_agent_guardrail,
    get_guardrail_setting,
    get_guardrail_settings,
    set_guardrail_setting,
)
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.regression,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@pytest.mark.asyncio
async def test_unavailable_guardrail_suspends_custom_agent_instances_without_rewriting_assignments() -> None:
    async with disposable_guardrail_tenant("tenant-disable") as (_tenant, db):
        agent = await db.upsert_agent({"name": f"Guardrail Tenant Gate {uuid.uuid4().hex}"})
        unassigned_agent = await db.upsert_agent({"name": f"Guardrail Unassigned {uuid.uuid4().hex}"})
        catalog = await db.get_db_guardrail(slug=MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert catalog is not None
        assert await db.assign_guardrail(agent.id, catalog["id"]) is True
        await assign_agent_guardrail(
            agent.id,
            MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy=None,
                model=None,
                replacement_message="Agent-specific limit.",
                config={"max_characters": 19},
                cadence="first_message",
            ),
            updated_by="tenant-disable-test",
        )
        before = await db.get_agent_guardrail_instance(agent.id, MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        warm_plan = await resolve_guardrail_execution_plan(agent.id)
        assert MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID in {item.slug for item in warm_plan.response_blocking}

        disabled = await set_guardrail_setting(
            MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
            policy=None,
            model=None,
            replacement_message=catalog["replacement_message"],
            config=catalog["config"],
            cadence=catalog["cadence"],
            available=False,
            updated_by="tenant-disable-test",
        )
        assert disabled["available"] is False
        disabled_plan = await resolve_guardrail_execution_plan(agent.id)
        assert MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID not in {item.slug for item in disabled_plan.response_blocking}
        assert await db.get_agent_guardrail_instance(agent.id, MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID) == before
        assert await db.assign_guardrail(unassigned_agent.id, catalog["id"]) is False
        await assign_agent_guardrail(
            agent.id,
            MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy=None,
                model=None,
                replacement_message="Agent-specific limit.",
                config={"max_characters": 19},
                cadence="first_message",
            ),
            updated_by="tenant-disable-test",
        )
        edited_while_disabled = await db.get_agent_guardrail_instance(agent.id, MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert edited_while_disabled is not None
        assert edited_while_disabled["instance_id"] == before["instance_id"]

        # Saving other agent settings must retain the unavailable assignment and its snapshot.
        await db.update_agent_configuration(
            agent.id, {"description": "Edited while unavailable"}, guardrail_ids=[catalog["id"]]
        )
        await tenant_bootstrap._sync_guardrail_catalog(db, get_current_tenant())
        still_disabled = {item["id"]: item for item in await get_guardrail_settings()}
        assert still_disabled[MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID]["available"] is False

        await set_guardrail_setting(
            MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
            policy=None,
            model=None,
            replacement_message=catalog["replacement_message"],
            config=catalog["config"],
            cadence=catalog["cadence"],
            available=True,
            updated_by="tenant-disable-test",
        )
        resumed = await resolve_guardrail_execution_plan(agent.id)
        runtime = next(item for item in resumed.response_blocking if item.slug == MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert runtime.config == {"max_characters": 19}
        assert runtime.replacement_message == "Agent-specific limit."
        assert runtime.cadence == "first_message"
        after = await db.get_agent_guardrail_instance(agent.id, MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert after is not None and before is not None
        for field in ("instance_id", "policy", "model", "config", "replacement_message", "cadence", "is_active"):
            assert after[field] == before[field]


@pytest.mark.asyncio
async def test_assignment_committed_by_another_worker_applies_to_the_next_resolve() -> None:
    async with disposable_guardrail_tenant("other-worker") as (_tenant, db):
        agent = await db.upsert_agent({"name": f"Guardrail Other Worker {uuid.uuid4().hex}"})
        catalog = await db.get_db_guardrail(slug=MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert catalog is not None
        assert await db.assign_guardrail(agent.id, catalog["id"]) is True
        warm_plan = await resolve_guardrail_execution_plan(agent.id)
        assert MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID in {item.slug for item in warm_plan.response_blocking}

        # A raw write stands in for another replica: nothing in this process is told about it.
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_guardrails SET is_active = false "
                    "WHERE agent_id = :agent_id AND guardrail_slug = :slug"
                ),
                {"agent_id": agent.id, "slug": MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID},
            )
            await session.commit()

        next_plan = await resolve_guardrail_execution_plan(agent.id)
        assert MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID not in {item.slug for item in next_plan.response_blocking}


@pytest.mark.asyncio
async def test_catalog_customization_and_hiding_do_not_change_agent_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_probe(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", _noop_probe)

    async with disposable_guardrail_tenant("settings") as (_tenant, db):
        settings = {item["id"]: item for item in await get_guardrail_settings()}
        assert set(settings) == {
            PII_GUARDRAIL_ID,
            ADHERENCE_GUARDRAIL_ID,
            ROOST_OPEN_SAFETY_GUARDRAIL_ID,
            PROMPT_INJECTION_GUARDRAIL_ID,
            MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
            EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID,
            CITATION_MARKUP_GUARDRAIL_ID,
        }
        default = await get_guardrail_setting(PII_GUARDRAIL_ID)
        assert default["model"] in default["available_models"]
        assert (await get_guardrail_setting(MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID))["available_models"] == []
        async with db.async_session_factory() as session:
            agent_id, guardrail_id = (
                await session.execute(
                    text(
                        """
                        SELECT agent.id, guardrail.id
                        FROM agents AS agent CROSS JOIN guardrails AS guardrail
                        WHERE agent.is_active = true
                          AND guardrail.slug = :slug
                        ORDER BY agent.created_at
                        LIMIT 1
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).one()
        assert await db.assign_guardrail(agent_id, str(guardrail_id)) is True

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
            ),
            updated_by="guardrail-agent-test",
        )
        agent_custom = await db.get_agent_guardrail_instance(agent_id, PII_GUARDRAIL_ID)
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
            updated_by="guardrail-disposable-test",
        )
        assert custom["is_custom"] is True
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
            available=True,
            updated_by="guardrail-disposable-test",
        )
        assert (restored["is_custom"], restored["available"]) == (False, True)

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
                        SELECT is_custom, available, updated_by_user_id
                        FROM guardrails
                        WHERE slug = :slug
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).one()
        assert persisted.is_custom is False
        assert persisted.available is True
        assert persisted.updated_by_user_id == "guardrail-disposable-test"

        async with db.async_session_factory() as session:
            instance = (
                await session.execute(
                    text(
                        """
                        SELECT policy, replacement_message, cadence, updated_by_user_id
                        FROM agent_guardrails
                        WHERE agent_id = :agent_id AND guardrail_slug = :slug AND is_active = true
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
async def test_bootstrap_refreshes_untouched_system_default_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with disposable_guardrail_tenant("bootstrap-refresh") as (_tenant, db):
        catalog_before = await get_guardrail_setting(PII_GUARDRAIL_ID)
        old_model = next(model for model in catalog_before["available_models"] if model != catalog_before["model"])

        async with db.async_session_factory() as session:
            agent_id, guardrail_id = (
                await session.execute(
                    text(
                        """
                        SELECT agent.id, guardrail.id
                        FROM agents AS agent CROSS JOIN guardrails AS guardrail
                        WHERE agent.is_active IS TRUE AND guardrail.slug = :slug
                        LIMIT 1
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).one()
            await db.assign_guardrail_if_absent_in_session(
                session,
                str(agent_id),
                str(guardrail_id),
                assignment_source="system_default",
            )
            await session.flush()
            await session.execute(
                text(
                    """
                    UPDATE guardrails
                    SET model = :model, default_model = :model, is_custom = false
                    WHERE slug = :slug
                    """
                ),
                {"slug": PII_GUARDRAIL_ID, "model": old_model},
            )
            await session.execute(
                text(
                    """
                    UPDATE agent_guardrails
                    SET model = :model
                    WHERE agent_id = :agent_id AND guardrail_slug = :slug
                    """
                ),
                {"agent_id": agent_id, "slug": PII_GUARDRAIL_ID, "model": old_model},
            )
            await session.commit()

        await tenant_bootstrap._sync_guardrail_catalog(db, get_current_tenant())

        catalog_after = await db.get_db_guardrail(slug=PII_GUARDRAIL_ID)
        instance = await db.get_agent_guardrail_instance(agent_id, PII_GUARDRAIL_ID)
        assert catalog_after is not None
        assert instance is not None
        assert catalog_after["model"] == catalog_before["model"]
        assert instance["model"] == catalog_after["model"]
        payload = agent_guardrail_instance_payload(instance, default_model=catalog_after["default_model"])
        assert payload["is_custom"] is False


@pytest.mark.asyncio
async def test_agent_instances_are_isolated_and_reassignment_takes_current_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop_probe(**_kwargs: object) -> None:
        return None

    monkeypatch.setattr(tenant_config_service, "probe_guardrail_model", _noop_probe)

    async with disposable_guardrail_tenant("instance-isolation") as (_tenant, db):
        settings = {item["id"]: item for item in await get_guardrail_settings()}
        default = settings[PII_GUARDRAIL_ID]
        guardrail = await db.get_db_guardrail(slug=PII_GUARDRAIL_ID)
        assert guardrail is not None
        agent_a = (await db.list_agents(limit=1))[0].id
        agent_b = await SubAgentService.create_agent(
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
        assert await db.assign_guardrail(agent_a, guardrail["id"]) is True
        assert await db.assign_guardrail(agent_b.id, guardrail["id"]) is True

        await assign_agent_guardrail(
            agent_a,
            PII_GUARDRAIL_ID,
            settings=GuardrailInstanceSettings(
                policy="Agent A policy",
                replacement_message="Agent A replacement",
                model=default["model"],
                config=default["config"],
                cadence="first_message",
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
            updated_by="catalog-test",
        )

        agent_c = await SubAgentService.create_agent(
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
            ),
            updated_by="agent-b-test",
        )
        await db.unassign_guardrail(agent_b.id, PII_GUARDRAIL_ID)
        assert PII_GUARDRAIL_ID not in {
            row["guardrail_slug"] for row in await db.list_agent_guardrail_instances(agent_b.id)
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

        assert await db.unassign_guardrail(agent_a, PII_GUARDRAIL_ID) is True
        assert await db.assign_guardrail(agent_a, guardrail["id"]) is True
        reassigned = await runtime(agent_a)
        assert (reassigned.policy, reassigned.replacement_message, reassigned.cadence) == (
            "New catalog policy",
            "New catalog replacement",
            "every_turn",
        )


@pytest.mark.asyncio
async def test_unavailable_guardrail_stops_running_unless_mandatory(monkeypatch: pytest.MonkeyPatch) -> None:
    async with disposable_guardrail_tenant("available-gate") as (_tenant, db):
        agent = await db.upsert_agent({"name": f"Guardrail Available Gate {uuid.uuid4().hex}"})
        catalog = await db.get_db_guardrail(slug=MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert catalog is not None
        assert await db.assign_guardrail(agent.id, catalog["id"]) is True
        assert MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID in {
            item.slug for item in (await resolve_guardrail_execution_plan(agent.id)).response_blocking
        }

        await set_guardrail_setting(
            MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
            policy=None,
            model=None,
            replacement_message=catalog["replacement_message"],
            config=catalog["config"],
            cadence=catalog["cadence"],
            available=False,
            updated_by="available-gate-test",
        )
        held = await db.get_agent_guardrail_instance(agent.id, MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
        assert held is not None and held["is_active"] is True
        unavailable_plan = await resolve_guardrail_execution_plan(agent.id)
        assert MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID not in {item.slug for item in unavailable_plan.response_blocking}

        mandatory_definitions = tuple(
            dataclasses.replace(definition, mandatory=True)
            if definition.slug == MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID
            else definition
            for definition in load_guardrail_definitions()
        )
        monkeypatch.setattr(execution, "load_guardrail_definitions", lambda: mandatory_definitions)
        mandatory_plan = await resolve_guardrail_execution_plan(agent.id)
        [mandatory] = [
            item for item in mandatory_plan.response_blocking if item.slug == MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID
        ]
        assert (mandatory.mandatory, mandatory.available) == (True, False)
        evaluation = await execution.evaluate_guardrails(
            "x" * (int(mandatory.config["max_characters"]) + 1),
            (mandatory,),
            stage="response",
            tenant=None,
            conversation_id=None,
            root_call_id=None,
            model_policy=None,
        )
        assert evaluation.passed is False

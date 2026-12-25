"""The guardrail catalog service over disposable PostgreSQL: instance customization, deletion and assignment writes.

Only the LLM boundaries are stubbed (the settings probe and the evaluator's model call).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any
import uuid

import pytest
from sqlalchemy import text

from agentflow_core.bootstrap.tenant_bootstrap import _sync_guardrail_catalog
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.guardrails import catalog as guardrail_catalog, llm_evaluator
from agentflow_core.guardrails.catalog import (
    GuardrailBuiltInError,
    GuardrailDeleteForbiddenError,
    GuardrailInstanceSettings,
    GuardrailNotFoundError,
    GuardrailUnavailableError,
    agent_guardrail_instance_payload,
    assign_agent_guardrail,
    create_guardrail,
    delete_guardrail,
    get_guardrail_setting,
    get_guardrail_settings,
    set_guardrail_setting,
)
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    GPT_OSS_SAFEGUARD_MODEL,
    PII_GUARDRAIL_ID,
)
from agentflow_core.guardrails.execution import evaluate_guardrails, resolve_guardrail_execution_plan
from agentflow_core.guardrails.llm_evaluator import GuardrailModelResponse
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.legacy_lifecycle import legacy_lifecycle_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


async def _no_probe(**_kwargs: object) -> None:
    return None


async def _instance(db: Any, agent_id: str, slug: str) -> dict[str, Any]:
    row = await AgentAssignmentStore(db).get_agent_guardrail_instance(agent_id, slug)
    assert row is not None
    setting = next(setting for setting in await get_guardrail_settings() if setting["id"] == slug)
    return dict(agent_guardrail_instance_payload(row, setting))


async def _shipped_pii_settings() -> GuardrailInstanceSettings:
    default = await get_guardrail_setting(PII_GUARDRAIL_ID)
    return GuardrailInstanceSettings(
        policy=default["default_policy"],
        model=default["default_model"],
        replacement_message=default["default_replacement_message"],
        config=default["default_config"],
        cadence=default["default_cadence"],
        check_every_n_messages=default["default_check_every_n_messages"],
        on_violation=default["default_on_violation"],
    )


@pytest.mark.asyncio
async def test_instance_customized_compares_against_its_catalog_rows_defaults() -> None:
    async with disposable_guardrail_tenant("customized") as (_tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Customized {uuid.uuid4().hex}"})
        shipped = await _shipped_pii_settings()
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="t")
        assert (await _instance(db, agent.id, PII_GUARDRAIL_ID))["customized"] is False

        for change in (
            {"cadence": "first_message"},
            {"check_every_n_messages": 2},
            {"replacement_message": "Remove the sensitive material."},
        ):
            await assign_agent_guardrail(
                agent.id,
                PII_GUARDRAIL_ID,
                settings=dataclasses.replace(shipped, **change),
                updated_by="t",
            )
            assert (await _instance(db, agent.id, PII_GUARDRAIL_ID))["customized"] is True, change

        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=shipped, updated_by="t")
        assert (await _instance(db, agent.id, PII_GUARDRAIL_ID))["customized"] is False


@pytest.mark.asyncio
async def test_workspace_guardrail_delete_permissions_and_effect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    async with disposable_guardrail_tenant("delete") as (_tenant, db):
        model = (await get_guardrail_setting(PII_GUARDRAIL_ID))["model"]
        assert model is not None

        async def create(created_by: str) -> str:
            setting = await create_guardrail(
                name="Workspace policy",
                description="",
                stage="response",
                execution_mode="blocking",
                policy="Answer only about revenue.",
                model=model,
                replacement_message="Outside the policy.",
                cadence="every_turn",
                check_every_n_messages=1,
                on_violation="correct",
                created_by=created_by,
            )
            return setting["id"]

        own = await create("creator")
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Delete {uuid.uuid4().hex}"})
        await assign_agent_guardrail(agent.id, own, settings=None, updated_by="creator")
        assert own in {item.slug for item in (await resolve_guardrail_execution_plan(agent.id)).response_blocking}

        with pytest.raises(GuardrailDeleteForbiddenError):
            await delete_guardrail(own, deleted_by="someone-else", is_tenant_admin=False)
        assert await GuardrailCatalogStore(db).get_db_guardrail(own) is not None
        assert await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, own) is not None

        await delete_guardrail(own, deleted_by="creator", is_tenant_admin=False)
        assert await GuardrailCatalogStore(db).get_db_guardrail(own) is None
        assert own not in {setting["id"] for setting in await get_guardrail_settings()}
        assert own not in {item.slug for item in (await resolve_guardrail_execution_plan(agent.id)).response_blocking}
        async with db.async_session_factory() as session:
            archived = (
                await session.execute(
                    text(
                        """
                        SELECT (g.archived_at IS NULL) AS guardrail_active, (a.archived_at IS NULL) AS instance_active
                        FROM guardrails g JOIN agent_guardrails a ON a.guardrail_id = g.id
                        WHERE g.slug = :slug AND a.agent_id = :agent_id
                        """
                    ),
                    {"slug": own, "agent_id": agent.id},
                )
            ).one()
        assert (archived.guardrail_active, archived.instance_active) == (False, False)
        with pytest.raises(GuardrailNotFoundError):
            await delete_guardrail(own, deleted_by="creator", is_tenant_admin=False)

        others = await create("creator")
        await delete_guardrail(others, deleted_by="tenant-admin", is_tenant_admin=True)
        assert await GuardrailCatalogStore(db).get_db_guardrail(others) is None

        with pytest.raises(GuardrailBuiltInError):
            await delete_guardrail(PII_GUARDRAIL_ID, deleted_by="tenant-admin", is_tenant_admin=True)
        assert await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID) is not None


@pytest.mark.asyncio
async def test_archived_catalog_guardrail_is_hidden_from_readers_until_the_catalog_sync_restores_it() -> None:
    """Fails when a catalog guardrail with ``archived_at`` set still reaches a reader or can be assigned, when the
    tenant catalog sync does not bring a built-in back, or when the legacy ``is_active`` stops following
    ``archived_at`` (CQ-093)."""
    async with disposable_guardrail_tenant("archived") as (tenant, db), legacy_lifecycle_schema(db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Archived {uuid.uuid4().hex}"})
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="t")

        async def readers() -> tuple[bool, ...]:
            plan = await resolve_guardrail_execution_plan(agent.id)
            setting = next(setting for setting in await get_guardrail_settings() if setting["id"] == PII_GUARDRAIL_ID)
            return (
                await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID) is not None,
                PII_GUARDRAIL_ID
                in {row["slug"] for row in await GuardrailCatalogStore(db).list_active_db_guardrails()},
                setting["model"] is not None,  # an archived built-in reads as awaiting initialization
                await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID) is not None,
                PII_GUARDRAIL_ID
                in {row["slug"] for row in await AgentAssignmentStore(db).list_agent_guardrail_instances(agent.id)},
                PII_GUARDRAIL_ID
                in {row["slug"] for row in await AgentAssignmentStore(db).list_active_agent_guardrails(agent.id)},
                bool(
                    (await AgentAssignmentStore(db).get_agent_refs_by_guardrail([PII_GUARDRAIL_ID]))[PII_GUARDRAIL_ID]
                ),
                PII_GUARDRAIL_ID
                in {
                    item.slug
                    for group in (
                        plan.prompt_blocking,
                        plan.prompt_background,
                        plan.response_blocking,
                        plan.response_background,
                    )
                    for item in group
                },
            )

        async def stored() -> tuple[bool, bool]:
            async with db.async_session_factory() as session:
                row = (
                    await session.execute(
                        text("SELECT archived_at IS NULL, is_active FROM guardrails WHERE slug = :slug"),
                        {"slug": PII_GUARDRAIL_ID},
                    )
                ).one()
            return (row[0], row[1])

        assert await readers() == (True,) * 8
        assert await stored() == (True, True)

        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE guardrails SET archived_at = now() WHERE slug = :slug"), {"slug": PII_GUARDRAIL_ID}
            )
            await session.commit()
        assert await readers() == (False,) * 8
        assert await stored() == (False, False)
        with pytest.raises(GuardrailUnavailableError):
            await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="t")

        await _sync_guardrail_catalog(db, tenant)
        assert await stored() == (True, True)
        assert await readers() == (True,) * 8


@pytest.mark.asyncio
async def test_an_assignment_racing_a_delete_never_leaves_an_active_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", _no_probe)
    async with disposable_guardrail_tenant("delete-race") as (_tenant, db):
        model = (await get_guardrail_setting(PII_GUARDRAIL_ID))["model"]
        assert model is not None
        slug = (
            await create_guardrail(
                name="Racing policy",
                description="",
                stage="prompt",
                execution_mode="background",
                policy="Flag secrets.",
                model=model,
                replacement_message="Blocked.",
                cadence="every_turn",
                check_every_n_messages=1,
                on_violation="correct",
                created_by="creator",
            )
        )["id"]
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Race {uuid.uuid4().hex}"})

        # The delete holds the catalog row; the assignment checked availability before the delete commits.
        async with db.async_session_factory() as deleting:
            assert await GuardrailCatalogStore(db).get_db_guardrail(slug, session=deleting, for_update=True) is not None
            await GuardrailCatalogStore(db).archive_db_guardrail_in_session(deleting, slug, archived_by="creator")
            assignment = asyncio.create_task(assign_agent_guardrail(agent.id, slug, settings=None, updated_by="t"))
            await asyncio.sleep(1)
            assert not assignment.done()
            await deleting.commit()
        with pytest.raises(GuardrailUnavailableError):
            await assignment
        async with db.async_session_factory() as session:
            active = (
                await session.execute(
                    text("SELECT count(*) FROM agent_guardrails WHERE agent_id = :agent_id AND archived_at IS NULL"),
                    {"agent_id": agent.id},
                )
            ).scalar_one()
        assert active == 0


@pytest.mark.asyncio
async def test_assignment_and_its_settings_commit_together(monkeypatch: pytest.MonkeyPatch) -> None:
    async with disposable_guardrail_tenant("assign-atomic") as (_tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Atomic {uuid.uuid4().hex}"})
        settings = await _shipped_pii_settings()

        async def fail(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("instance settings write failed")

        monkeypatch.setattr(GuardrailAssignmentStore, "update_agent_guardrail_instance_in_session", fail)
        with pytest.raises(RuntimeError, match="instance settings write failed"):
            await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=settings, updated_by="t")
        assert await AgentAssignmentStore(db).get_agent_guardrail_instance(agent.id, PII_GUARDRAIL_ID) is None

        monkeypatch.undo()
        with pytest.raises(ValueError, match="model must be one of"):
            await set_guardrail_setting(
                PII_GUARDRAIL_ID,
                policy="Policy.",
                replacement_message="Blocked.",
                model="not/a-tenant-model",
                config={},
                cadence="every_turn",
                check_every_n_messages=1,
                on_violation="correct",
                available=None,
                updated_by="t",
            )
        with pytest.raises(ValueError, match="only for response guardrails"):
            await set_guardrail_setting(
                PII_GUARDRAIL_ID,
                policy="Policy.",
                replacement_message="Blocked.",
                model=(await get_guardrail_setting(PII_GUARDRAIL_ID))["model"],
                config={},
                cadence="every_turn",
                check_every_n_messages=1,
                on_violation="replace",
                available=None,
                updated_by="t",
            )


@pytest.mark.asyncio
async def test_a_failed_policy_native_evaluation_is_not_rerun_on_another_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def model_call(**kwargs: Any) -> GuardrailModelResponse:
        calls.append(kwargs["model"])
        if kwargs["model"] == GPT_OSS_SAFEGUARD_MODEL:
            raise RuntimeError("policy-native provider unavailable")
        clear = {"state": 0, "label": "", "evidence": "", "triggered_guardrail_ids": []}
        return GuardrailModelResponse(content=json.dumps(clear), finish_reason="stop")

    monkeypatch.setattr(llm_evaluator, "call_guardrail_model", model_call)
    async with disposable_guardrail_tenant("no-fallback") as (tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail No Fallback {uuid.uuid4().hex}"})
        for slug in (PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID):
            await assign_agent_guardrail(agent.id, slug, settings=None, updated_by="t")
        other_model = (await get_guardrail_setting(ADHERENCE_GUARDRAIL_ID))["model"]
        assert other_model is not None and other_model != GPT_OSS_SAFEGUARD_MODEL
        # The admin chose the policy-native model for PII; the tenant can run it through OpenRouter.
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE agent_guardrails a SET model = :model FROM guardrails g "
                    "WHERE g.id = a.guardrail_id AND g.slug = :slug AND a.agent_id = :agent_id"
                ),
                {"model": GPT_OSS_SAFEGUARD_MODEL, "slug": PII_GUARDRAIL_ID, "agent_id": agent.id},
            )
            await session.commit()
        policy = await get_tenant_llm_service().get_model_policy(tenant)
        policy = dataclasses.replace(
            policy,
            configured_providers=policy.configured_providers | {"openrouter"},
            enabled_models=policy.enabled_models | {GPT_OSS_SAFEGUARD_MODEL},
        )
        plan = await resolve_guardrail_execution_plan(agent.id)
        prompt_background = tuple(
            item for item in plan.prompt_background if item.slug in {PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID}
        )
        assert {item.slug for item in prompt_background} == {PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID}

        with pytest.raises(RuntimeError, match="policy-native provider unavailable"):
            await evaluate_guardrails(
                "My card number is 4111 1111 1111 1111.",
                prompt_background,
                stage="prompt",
                tenant=tenant,
                conversation_id=f"conv-{uuid.uuid4().hex}",
                root_call_id=f"call-{uuid.uuid4().hex}",
                model_policy=policy,
                conversation_context=(),
            )
        # Each assigned model ran once; the failed PII check was never sent to the other guardrail's model.
        assert sorted(calls) == sorted([GPT_OSS_SAFEGUARD_MODEL, other_model])

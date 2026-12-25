"""The guardrail execution plan an agent's assignments resolve to, over the session PostgreSQL tenant.

Assignments are written through the catalog service and read back through ``resolve_guardrail_execution_plan``;
runtime resource decisions come from the authenticated principal, as a scoped SDK caller's do.
"""

from __future__ import annotations

import uuid

import pytest

from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.guardrails.catalog import assign_agent_guardrail, set_guardrail_setting
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from agentflow_core.guardrails.definitions import load_guardrail_definitions
from agentflow_core.guardrails.execution import resolve_guardrail_execution_plan
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _slugs(group: tuple) -> list[str]:
    return [item.slug for item in group]


async def test_every_built_in_lands_in_its_stage_and_mode_and_first_message_checks_stop_after_the_first(
    session_tenant: str,  # noqa: ARG001 - binds the session tenant
) -> None:
    """Fails when a built-in runs at the wrong stage or mode, a first-message check keeps running on later messages,
    or a built-in loses the dialogue use its definition declares."""
    db = await get_database()
    agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Plan {uuid.uuid4().hex}"})
    for definition in load_guardrail_definitions():
        await assign_agent_guardrail(agent.id, definition.slug, settings=None, updated_by="plan-test")

    plan = await resolve_guardrail_execution_plan(agent.id)
    first, later = plan.for_turn(user_message_number=1), plan.for_turn(user_message_number=2)

    assert _slugs(first.prompt_background) == [ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID]
    assert (first.prompt_blocking, first.response_blocking, first.response_background) == ((), (), ())
    assert _slugs(later.prompt_background) == [PII_GUARDRAIL_ID]

    assert {item.slug: item.uses_conversation_context for item in plan.prompt_background} == {
        ADHERENCE_GUARDRAIL_ID: True,
        PII_GUARDRAIL_ID: False,
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: False,
    }


def _scoped_principal(*, slug: str, enabled: bool):
    return authenticated_principal_fixture(
        user_id="guardrail-scope-user",
        tenant_name=require_resolved_tenant_name(),
        runtime_provider="external",
        runtime_scope_path=[{"scopeType": "hq", "scopeId": "hq-1"}],
        runtime_context={
            "effectiveConfigDetail": {
                "resourceDecisions": [
                    {
                        "version": "v1",
                        "resource_type": "guardrail",
                        "resource_id": slug,
                        "strategy": "enablement",
                        "binding_action": "add" if enabled else "remove",
                        "enabled": enabled,
                        "scope_type": "hq",
                        "scope_id": "hq-1",
                        "registered": True,
                    }
                ]
            }
        },
    )


async def test_a_scoped_caller_can_remove_a_guardrail_but_never_restore_an_unavailable_one() -> None:
    """Fails when a scope's removal decision does not stop an assigned guardrail for that caller, or a scope's
    enablement runs a guardrail the workspace made unavailable."""
    async with disposable_guardrail_tenant("plan-scope") as (_tenant, db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Scope {uuid.uuid4().hex}"})
        for slug in (ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID):
            await assign_agent_guardrail(agent.id, slug, settings=None, updated_by="scope-test")

        set_auth_principal(_scoped_principal(slug=ADHERENCE_GUARDRAIL_ID, enabled=False))
        try:
            removed = await resolve_guardrail_execution_plan(agent.id)
        finally:
            set_auth_principal(None)
        assert _slugs(removed.prompt_background) == [PII_GUARDRAIL_ID]

        catalog = await GuardrailCatalogStore(db).get_db_guardrail(PII_GUARDRAIL_ID)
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
            updated_by="scope-test",
        )
        set_auth_principal(_scoped_principal(slug=PII_GUARDRAIL_ID, enabled=True))
        try:
            restored = await resolve_guardrail_execution_plan(agent.id)
        finally:
            set_auth_principal(None)
        assert _slugs(restored.prompt_background) == [ADHERENCE_GUARDRAIL_ID]

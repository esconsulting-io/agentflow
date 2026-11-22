"""The guardrail execution plan an agent's assignments resolve to, over the session PostgreSQL tenant.

Assignments are written through the catalog service and read back through ``resolve_guardrail_execution_plan``;
runtime resource decisions come from the authenticated principal, as a scoped SDK caller's do.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
import uuid

import pytest

from framework.context.tool_context import set_auth_principal
from framework.database.connection import get_database
from framework.guardrails.catalog import assign_agent_guardrail, set_guardrail_setting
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
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.guardrail_conversations import bound_session_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@pytest.fixture
async def session_tenant() -> AsyncIterator[str]:
    async with bound_session_tenant() as name:
        yield name


def _slugs(group: tuple) -> list[str]:
    return [item.slug for item in group]


@pytest.mark.asyncio
async def test_every_built_in_lands_in_its_stage_and_mode_and_first_message_checks_stop_after_the_first(
    session_tenant: str,  # noqa: ARG001 - binds the session tenant
) -> None:
    """Fails when a built-in runs at the wrong stage or mode, a first-message check keeps running on later messages,
    or a built-in loses the dialogue use or steering its definition declares."""
    db = await get_database()
    agent = await db.upsert_agent({"name": f"Guardrail Plan {uuid.uuid4().hex}"})
    for definition in load_guardrail_definitions():
        await assign_agent_guardrail(agent.id, definition.slug, settings=None, updated_by="plan-test")

    plan = await resolve_guardrail_execution_plan(agent.id)
    first, later = plan.for_turn(user_message_number=1), plan.for_turn(user_message_number=2)

    assert _slugs(first.prompt_blocking) == [PROMPT_INJECTION_GUARDRAIL_ID]
    assert _slugs(first.prompt_background) == [ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID, ROOST_OPEN_SAFETY_GUARDRAIL_ID]
    assert _slugs(first.response_blocking) == [
        CITATION_MARKUP_GUARDRAIL_ID,
        EMAIL_HTML_COMPATIBILITY_GUARDRAIL_ID,
        MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    ]
    assert first.response_background == ()
    assert _slugs(later.prompt_blocking) == [PROMPT_INJECTION_GUARDRAIL_ID]
    assert _slugs(later.prompt_background) == [PII_GUARDRAIL_ID]
    assert later.response_blocking == first.response_blocking

    assert {item.slug: item.uses_conversation_context for item in plan.prompt_background} == {
        ADHERENCE_GUARDRAIL_ID: True,
        PII_GUARDRAIL_ID: False,
        ROOST_OPEN_SAFETY_GUARDRAIL_ID: False,
    }
    assert [item.slug for item in plan.prompt_blocking if item.user_prompt_only] == [PROMPT_INJECTION_GUARDRAIL_ID]
    length = next(item for item in plan.response_blocking if item.slug == MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID)
    assert length.steering is not None
    assert plan.response_steering() == (length.steering(length.config),)


def _scoped_principal(*, slug: str, enabled: bool) -> SimpleNamespace:
    return SimpleNamespace(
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


@pytest.mark.asyncio
async def test_a_scoped_caller_can_remove_a_guardrail_but_never_restore_an_unavailable_one() -> None:
    """Fails when a scope's removal decision does not stop an assigned guardrail for that caller, or a scope's
    enablement runs a guardrail the workspace made unavailable."""
    async with disposable_guardrail_tenant("plan-scope") as (_tenant, db):
        agent = await db.upsert_agent({"name": f"Guardrail Scope {uuid.uuid4().hex}"})
        for slug in (MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID, PII_GUARDRAIL_ID):
            await assign_agent_guardrail(agent.id, slug, settings=None, updated_by="scope-test")

        set_auth_principal(_scoped_principal(slug=MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID, enabled=False))
        try:
            removed = await resolve_guardrail_execution_plan(agent.id)
        finally:
            set_auth_principal(None)
        assert removed.response_blocking == ()
        assert _slugs(removed.prompt_background) == [PII_GUARDRAIL_ID]

        catalog = await db.get_db_guardrail(PII_GUARDRAIL_ID)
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
        assert restored.prompt_background == ()
        assert _slugs(restored.response_blocking) == [MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID]

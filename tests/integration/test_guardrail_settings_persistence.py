"""Production-shaped guardrail settings lifecycle over disposable PostgreSQL."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text

from framework.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    MAXIMUM_RESPONSE_LENGTH_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    PROMPT_INJECTION_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
)
from framework.guardrails.execution import resolve_guardrail_execution_plan
from framework.services import tenant_config_service
from framework.services.tenant_config_service import (
    get_guardrail_settings,
    set_guardrail_available_in_catalog,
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
async def test_settings_write_reaches_runtime_and_defaults_can_be_restored(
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
        }
        default = settings[PII_GUARDRAIL_ID]
        async with db.async_session_factory() as session:
            agent_id = (
                await session.execute(
                    text(
                        """
                        SELECT agent.id
                        FROM agents AS agent
                        JOIN agent_guardrails AS assignment ON assignment.agent_id = agent.id
                        JOIN guardrails AS guardrail ON guardrail.id = assignment.guardrail_id
                        WHERE agent.is_active = true
                          AND assignment.is_active = true
                          AND guardrail.slug = :slug
                        ORDER BY agent.created_at
                        LIMIT 1
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).scalar_one()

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
        assert custom["available_in_catalog"] is True

        first_plan = await resolve_guardrail_execution_plan(agent_id, is_first_message=True)
        custom_runtime = next(item for item in first_plan.prompt_background if item.slug == PII_GUARDRAIL_ID)
        assert custom_runtime.policy == "Test-only custom policy."
        assert custom_runtime.replacement_message == "Test-only replacement."
        assert custom_runtime.cadence == "first_message"

        hidden = await set_guardrail_available_in_catalog(
            PII_GUARDRAIL_ID,
            available=False,
            updated_by="guardrail-disposable-test",
        )
        assert hidden["available_in_catalog"] is False
        hidden_plan = await resolve_guardrail_execution_plan(agent_id, is_first_message=True)
        assert PII_GUARDRAIL_ID in {item.slug for item in hidden_plan.prompt_background}

        restored = await set_guardrail_setting(
            PII_GUARDRAIL_ID,
            policy=default["default_policy"],
            replacement_message=default["default_replacement_message"],
            model=default["default_model"],
            config=default["default_config"],
            cadence=default["cadence"],
            updated_by="guardrail-disposable-test",
        )
        assert restored["is_custom"] is False

        default_plan = await resolve_guardrail_execution_plan(agent_id, is_first_message=False)
        default_runtime = next(item for item in default_plan.prompt_background if item.slug == PII_GUARDRAIL_ID)
        assert default_runtime.policy == default["default_policy"]
        assert default_runtime.replacement_message == default["default_replacement_message"]
        assert default_runtime.cadence == default["cadence"]

        async with db.async_session_factory() as session:
            persisted = (
                await session.execute(
                    text(
                        """
                        SELECT is_custom, available_in_catalog, updated_by_user_id
                        FROM guardrails
                        WHERE slug = :slug
                        """
                    ),
                    {"slug": PII_GUARDRAIL_ID},
                )
            ).one()
        assert persisted.is_custom is False
        assert persisted.available_in_catalog is False
        assert persisted.updated_by_user_id == "guardrail-disposable-test"

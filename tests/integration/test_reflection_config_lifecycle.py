"""End-to-end reflection-config lifecycle against a real tenant database.

These are the tests that actually catch the regressions the unit suite cannot:
the unit tests hand-build fake ``agents`` rows and fake ``tenant_config`` SELECT
tuples, so a broken migration, an unmapped ORM column, or a mis-threaded policy
query passes every one of them. This module drives the real write/read paths:

- ``agents.reflection_criteria`` survives a real create -> read -> clear cycle
  (catches migration / ORM / ``agent_model_to_config`` drift);
- ``tenant_config.default_reflection_model`` set through the service is loaded
  back by ``get_model_policy`` (catches a mis-threaded policy SELECT);
- the judge resolver honours that persisted tenant default over the platform
  default (the whole point of the feature), end to end;
- the tenant-default setter rejects an unsupported model against the real
  tenant policy instead of persisting a judge that would break verdicts.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import text

from config.settings import DEFAULT_REFLECTION_LLM_MODEL
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.llm.model_registry import (
    get_model_category,
    supports_json_schema_response_format,
)
from framework.models.agent_models import AgentConfig
from framework.services.tenant_llm_service import (
    get_tenant_llm_service,
    resolve_reflection_model,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (os.getenv("DATABASE_URL") and os.getenv("TENANT")),
        reason="DATABASE_URL or TENANT required",
    ),
]

TENANT = os.getenv("TENANT", "syncly")
_TEST_USER = "reflection-config-integration-test"


@pytest.fixture(autouse=True)
def _tenant_context():
    set_current_tenant(TENANT)
    try:
        yield
    finally:
        set_current_tenant(None)


@pytest.fixture(autouse=True)
async def _fresh_db_instance():
    await close_database()
    yield
    await close_database()


async def _delete_agent(db, agent_id: str) -> None:
    async with db.async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :agent_id"), {"agent_id": agent_id})
        await session.commit()


async def _alternate_enabled_judge(policy) -> str | None:
    """An enabled, schema-capable chat model that is NOT the platform default.

    Chosen from the live tenant policy so the assertion survives catalog drift.
    """
    candidates = sorted(
        model
        for model in policy.enabled_models
        if model != DEFAULT_REFLECTION_LLM_MODEL
        and get_model_category(model) == "chat"
        and policy.is_model_enabled(model)
        and supports_json_schema_response_format(model)
    )
    return candidates[0] if candidates else None


async def test_reflection_criteria_persists_through_real_agent_row() -> None:
    db = await get_database()
    agent_id = f"reflection-criteria-{uuid.uuid4().hex}"
    try:
        await db.create_agent(
            AgentConfig(
                id=agent_id,
                name=f"Reflection Criteria {uuid.uuid4().hex}",
                description="temporary integration-test agent",
                created_by_user_id=_TEST_USER,
                is_system_agent=False,
                reflection_criteria="Always cite the source table.",
            )
        )

        stored = await db.get_agent(agent_id)
        assert stored.reflection_criteria == "Always cite the source table."

        # Clearing writes an empty rubric addendum without dropping the row.
        await db.update_agent_configuration(agent_id, {"reflection_criteria": ""})
        cleared = await db.get_agent(agent_id)
        assert not cleared.reflection_criteria
    finally:
        await _delete_agent(db, agent_id)


async def test_tenant_default_reflection_model_round_trips_and_drives_resolver() -> None:
    service = get_tenant_llm_service()
    policy = await service.get_model_policy(TENANT)
    alternate = await _alternate_enabled_judge(policy)
    if alternate is None:
        pytest.skip("Tenant has no enabled schema-capable chat model distinct from the platform default")

    try:
        await service.set_default_reflection_model(TENANT, alternate, updated_by=_TEST_USER)

        # The persisted default is loaded back by the policy read path...
        reloaded = await service.get_model_policy(TENANT)
        assert reloaded.default_reflection_model == alternate

        # ...and the resolver honours it over the platform default when the
        # agent carries no usable override of its own.
        assert await resolve_reflection_model(TENANT, None) == alternate
    finally:
        await service.set_default_reflection_model(TENANT, None, updated_by=_TEST_USER)


async def test_set_default_reflection_model_rejects_unsupported_model() -> None:
    service = get_tenant_llm_service()
    with pytest.raises(ValueError):
        await service.set_default_reflection_model(
            TENANT,
            "openai/definitely-not-a-real-model",
            updated_by=_TEST_USER,
        )
    # A rejected write must not leave a partial default behind.
    assert (await service.get_model_policy(TENANT)).default_reflection_model is None

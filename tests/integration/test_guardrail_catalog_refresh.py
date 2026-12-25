"""Real catalog convergence over a disposable tenant database."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import event, text

from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.guardrail_assignments import GuardrailAssignmentStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.guardrails.catalog_store import GuardrailCatalogStore
from agentflow_core.guardrails.definition import GuardrailCadence, GuardrailDefinition
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

_MODELS = ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"]


def _definition(
    slug: str, *, policy: str, cadence: GuardrailCadence = "every_turn", check_every_n_messages: int = 1
) -> GuardrailDefinition:
    return GuardrailDefinition(
        default_check_every_n_messages=check_every_n_messages,
        slug=slug,
        label=slug,
        description="test guardrail",
        stage="prompt",
        execution_mode="background",
        evaluator_type="llm",
        default_policy=policy,
        default_replacement_message="block",
        cadence=cadence,
    )


@pytest.mark.asyncio
async def test_catalog_refresh_updates_defaults_without_overwriting_tenant_state() -> None:
    async with disposable_guardrail_tenant("catalog") as (_tenant, db):
        await GuardrailCatalogStore(db).upsert_db_guardrails(
            [
                (_definition("test_plain", policy="old policy"), _MODELS[0]),
                (_definition("test_custom", policy="old policy", cadence="first_message"), _MODELS[0]),
            ]
        )
        plain_id = (await GuardrailCatalogStore(db).get_db_guardrail("test_plain"))["id"]
        untouched = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Untouched {uuid.uuid4().hex}"})
        edited = await AgentDefinitionStore(db).upsert_agent({"name": f"Guardrail Edited {uuid.uuid4().hex}"})
        async with db.async_session_factory() as session:
            for agent in (untouched, edited):
                await GuardrailAssignmentStore(db).assign_guardrails_in_session(
                    session, agent.id, [plain_id], assigned_by="catalog-test"
                )
            await session.execute(
                text("UPDATE agent_guardrails SET policy = 'agent policy' WHERE agent_id = :agent_id"),
                {"agent_id": edited.id},
            )
            await session.execute(
                text(
                    """
                    UPDATE guardrails
                    SET policy = 'tenant policy',
                        model = :model,
                        customized = true,
                        available = false,
                        updated_by_user_id = 'auth0|tenant-admin'
                    WHERE slug = 'test_custom'
                    """
                ),
                {"model": _MODELS[1]},
            )
            await session.commit()

        statements: list[str] = []

        def record(_conn, _cursor, statement, *_args):
            statements.append(statement)

        engine = db.engine.sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            await GuardrailCatalogStore(db).upsert_db_guardrails(
                [
                    (_definition("test_plain", policy="new policy", check_every_n_messages=3), _MODELS[1]),
                    (_definition("test_custom", policy="new policy", check_every_n_messages=3), _MODELS[1]),
                ]
            )
        finally:
            event.remove(engine, "before_cursor_execute", record)
        # Every definition converges in one statement, whatever the catalog size.
        assert len(statements) == 1

        plain = await GuardrailCatalogStore(db).get_db_guardrail("test_plain")
        custom = await GuardrailCatalogStore(db).get_db_guardrail("test_custom")
        assert {
            "policy": plain["policy"],
            "model": plain["model"],
            "default_policy": plain["default_policy"],
            "cadence": plain["cadence"],
            "check_every_n_messages": plain["check_every_n_messages"],
            "customized": plain["customized"],
        } == {
            "policy": "new policy",
            "model": _MODELS[1],
            "default_policy": "new policy",
            "cadence": "every_turn",
            "check_every_n_messages": 3,
            "customized": False,
        }
        assert {
            "policy": custom["policy"],
            "model": custom["model"],
            "default_policy": custom["default_policy"],
            "cadence": custom["cadence"],
            "default_cadence": custom["default_cadence"],
            "check_every_n_messages": custom["check_every_n_messages"],
            "default_check_every_n_messages": custom["default_check_every_n_messages"],
            "available": custom["available"],
            "updated_by_user_id": custom["updated_by_user_id"],
            "customized": custom["customized"],
        } == {
            "policy": "tenant policy",
            "model": _MODELS[1],
            "default_policy": "new policy",
            "cadence": "first_message",
            "default_cadence": "every_turn",
            "check_every_n_messages": 1,
            "default_check_every_n_messages": 3,
            "available": False,
            "updated_by_user_id": "auth0|tenant-admin",
            "customized": True,
        }
        active_slugs = {row["slug"] for row in await GuardrailCatalogStore(db).list_active_db_guardrails()}
        assert "test_custom" in active_slugs

        # An instance still on the previous defaults follows the new ones; an edited instance keeps its settings.
        following = await AgentAssignmentStore(db).get_agent_guardrail_instance(untouched.id, "test_plain")
        kept = await AgentAssignmentStore(db).get_agent_guardrail_instance(edited.id, "test_plain")
        assert (following["policy"], following["model"], following["check_every_n_messages"]) == (
            "new policy",
            _MODELS[1],
            3,
        )
        assert (kept["policy"], kept["model"], kept["check_every_n_messages"]) == ("agent policy", _MODELS[0], 1)

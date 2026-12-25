"""Retiring the definition-less built-in guardrails from a tenant that still holds them, over disposable PostgreSQL."""

from __future__ import annotations

import importlib
import json
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.guardrails import evaluation_store
from agentflow_core.guardrails.catalog import assign_agent_guardrail, get_guardrail_settings
from agentflow_core.guardrails.constants import (
    ADHERENCE_GUARDRAIL_ID,
    PII_GUARDRAIL_ID,
    ROOST_OPEN_SAFETY_GUARDRAIL_ID,
    GuardrailEvaluationStatus,
)
from agentflow_core.guardrails.definition import guardrail_id_for
from agentflow_core.guardrails.execution import GuardrailEvaluation, resolve_guardrail_execution_plan
from agentflow_core.guardrails.review import build_guardrail_evaluation_record, guardrail_review_from_run_metadata
from tests.fixtures.disposable_guardrail_tenant import disposable_guardrail_tenant
from tests.fixtures.legacy_lifecycle import legacy_lifecycle_schema

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]

# slug -> (stage, execution mode, config) as the previous release's bootstrap wrote each built-in. That bootstrap
# also reactivated a row that already existed, which the seed below repeats for rows earlier revisions created.
_RETIRED = {
    "prompt_injection_detection": ("prompt", "blocking", {}),
    "citation_markup": ("response", "blocking", {}),
    "email_html_compatibility": ("response", "blocking", {}),
    "maximum_response_length": ("response", "blocking", {"max_characters": 10000}),
}


@pytest.mark.asyncio
async def test_a_tenant_holding_the_retired_guardrails_lists_resolves_and_reviews_after_the_upgrade(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a tenant that assigned a retired built-in cannot list its guardrails or resolve an agent turn after
    the upgrade, when the upgrade touches a guardrail that still ships, or when a stored evaluation naming a retired
    guardrail stops rendering."""
    migration = importlib.import_module("agentflow_core.migrations.versions.0371_retire_deterministic_guardrails")
    async with disposable_guardrail_tenant("retire-builtins") as (_tenant, db), legacy_lifecycle_schema(db):
        agent = await AgentDefinitionStore(db).upsert_agent({"name": f"Retired Guardrails {uuid.uuid4().hex}"})
        await assign_agent_guardrail(agent.id, PII_GUARDRAIL_ID, settings=None, updated_by="retire-test")
        async with db.async_session_factory() as session:
            for slug, (stage, execution_mode, config) in _RETIRED.items():
                parameters = {
                    "id": guardrail_id_for(slug),
                    "slug": slug,
                    "stage": stage,
                    "execution_mode": execution_mode,
                    "config": json.dumps(config),
                    "agent_id": agent.id,
                    "instance_id": str(uuid.uuid4()),
                }
                await session.execute(
                    sa.text(
                        """
                        INSERT INTO guardrails (
                            id, slug, label, stage, execution_mode, evaluator_type, config, replacement_message,
                            cadence, default_config, default_replacement_message, default_cadence,
                            created_at, updated_at, is_active
                        ) VALUES (
                            CAST(:id AS uuid), :slug, :slug, :stage, :execution_mode, 'deterministic',
                            CAST(:config AS jsonb), 'Blocked.', 'every_turn', CAST(:config AS jsonb), 'Blocked.',
                            'every_turn', NOW(), NOW(), true
                        )
                        ON CONFLICT (id) DO UPDATE SET is_active = true
                        """
                    ),
                    parameters,
                )
                await session.execute(
                    sa.text(
                        """
                        INSERT INTO agent_guardrails (
                            agent_id, guardrail_id, instance_id, config, replacement_message, cadence, is_active
                        ) VALUES (
                            :agent_id, CAST(:id AS uuid), CAST(:instance_id AS uuid), CAST(:config AS jsonb),
                            'Blocked.', 'every_turn', true
                        )
                        """
                    ),
                    parameters,
                )
            await session.commit()

        conversation = await ConversationService.create_conversation(agent_id=agent.id, title="Retired guardrails")
        run = await ConversationService.create_run(conversation_id=conversation.id, user_id="retire-test")
        await evaluation_store.record_run_guardrail_evaluation(
            run.id,
            "response:blocking",
            build_guardrail_evaluation_record(
                status=GuardrailEvaluationStatus.BLOCKED,
                stage="response",
                execution_mode="blocking",
                guardrail_ids=["citation_markup", "maximum_response_length"],
                latency_ms=3,
                verdict=GuardrailEvaluation(
                    passed=False,
                    state=1,
                    label="Response too long",
                    triggered_guardrail_ids=("maximum_response_length",),
                ),
            ),
        )

        with pytest.raises(RuntimeError, match="Unknown guardrail catalog rows"):
            await get_guardrail_settings()
        with pytest.raises(ValueError, match="Unknown guardrail instance"):
            await resolve_guardrail_execution_plan(agent.id)

        engine = sa.create_engine(db.config.connection_string.replace("+asyncpg", "+psycopg"))
        try:
            with engine.begin() as connection:
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
                migration.upgrade()
                migration.upgrade()
        finally:
            engine.dispose()

        settings = await get_guardrail_settings()
        assert [setting["id"] for setting in settings] == [
            PII_GUARDRAIL_ID,
            ADHERENCE_GUARDRAIL_ID,
            ROOST_OPEN_SAFETY_GUARDRAIL_ID,
        ]
        assert [row["slug"] for row in await AgentAssignmentStore(db).list_agent_guardrail_instances(agent.id)] == [
            PII_GUARDRAIL_ID
        ]

        plan = await resolve_guardrail_execution_plan(agent.id)
        turn = plan.for_turn(user_message_number=1)
        assert [item.slug for item in turn.prompt_background] == [PII_GUARDRAIL_ID]
        assert (turn.prompt_blocking, turn.response_blocking, turn.response_background) == ((), (), ())

        async with db.async_session_factory() as session:
            catalog = {
                row.slug: row.is_active
                for row in await session.execute(sa.text("SELECT slug, is_active FROM guardrails"))
            }
            instances = {
                row.slug: row.is_active
                for row in await session.execute(
                    sa.text(
                        "SELECT g.slug, a.is_active FROM agent_guardrails a JOIN guardrails g ON g.id = a.guardrail_id "
                        "WHERE a.agent_id = :agent_id"
                    ),
                    {"agent_id": agent.id},
                )
            }
        assert {slug for slug, is_active in catalog.items() if not is_active} == set(_RETIRED)
        assert instances == {PII_GUARDRAIL_ID: True, **dict.fromkeys(_RETIRED, False)}

        stored = await ConversationService.get_run(run.id)
        assert stored is not None
        review = guardrail_review_from_run_metadata(stored.metadata)
        assert review is not None
        assert review["status"] == "blocked"
        assert review["label"] == "Response too long"
        assert review["triggered_guardrail_ids"] == ["maximum_response_length"]

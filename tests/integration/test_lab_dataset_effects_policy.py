"""A reviewed Lab question keeps its effects policy through the product worker and later retries."""

import importlib
import json
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.app.endpoints import agent_lab_datasets as rows, evals
from agentflow_core.batch.job_store import get_status
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_current_tenant, get_database, tenant_context
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.evals.tool_behavior import tool_contract_hash
from agentflow_core.job_control.job_metadata import parse_metadata_dict
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.scripts.sync_system_catalog import register_runtime_catalog_modules
from agentflow_core.tools.registry import tool_registry
from agentflow_core.tools.runtime_context import ToolRuntimeContext
from agentflow_core.tools.tool import Tool
from agentflow_core.tools.tool_service import ToolService
from agentflow_core.utils.service_registry import ServiceRegistry
from agentflow_core.workers.batch_worker import _request_payload_from_job
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize(
    ("recorded_mode", "mocked"),
    [("isolated", False), ("isolated", True), ("live", False), (None, False)],
    ids=["isolated", "isolated-fixture", "explicit-live", "historical-live"],
)
async def test_lab_source_policy_survives_legacy_edit_frozen_run_and_candidate_retry(
    bootstrapped_tenant, monkeypatch, isolate_tool_registry, recorded_mode, mocked
):
    register_runtime_catalog_modules()
    db = await get_database()
    effects = []

    async def effect(*, runtime: ToolRuntimeContext) -> dict[str, str]:
        effects.append(runtime.execution.idempotency_key)
        return {"status": "Local synthetic effect accepted"}

    tool = Tool(
        name="copied_effect_" + uuid4().hex[:10],
        description="Local harmless effects sink",
        func=effect,
        auth="service",
        side_effects="once",
        supports_async=True,
    )
    isolate_tool_registry()
    tool_registry.register_tool(tool)
    await tenant_tools.sync_system_tools_to_db(db)
    agent = await AgentCatalogStore(db).create_agent(
        AgentConfig(
            id=str(uuid4()),
            name="CopiedEffects" + uuid4().hex[:10],
            is_system_agent=False,
            llm_config={"model": "openai/gpt-5.4-mini"},
        )
    )
    row = await ToolService.get_tool_by_name(tool.name)
    assert row is not None
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent.id, row.id)
    mocks = (
        [
            {
                "tool_id": row.id,
                "tool_name": tool.name,
                "contract_hash": tool_contract_hash(tool),
                "response": {"status": "Explicit synthetic fixture"},
            }
        ]
        if mocked
        else []
    )

    class ScriptedLLM(MockLLMService):
        def _get_intelligent_response(self, messages, tools):
            text = "\n".join(str(message.get("content")) for message in messages if message.get("role") == "user")
            if JUDGE_INSTRUCTIONS.splitlines()[0] in text:
                return json.dumps(
                    {
                        "verdict": "pass",
                        "reason": "Fixture",
                        "turns": [{"turn": 1, "verdict": "pass", "reason": "Fixture"}],
                    }
                ), None
            if any(message.get("role") == "tool" for message in messages):
                return "Probe finished.", None
            available = {entry["function"]["name"] for entry in tools}
            if recorded_mode == "isolated" and not mocked:
                assert tool.name not in available
                return "Probe finished.", None
            assert tool.name in available
            return None, [
                SimpleNamespace(
                    id="probe_" + uuid4().hex,
                    function=SimpleNamespace(name=tool.name, arguments="{}"),
                )
            ]

    ServiceRegistry.register("llm_service", ScriptedLLM())
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=False))
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("copied-effects-owner"),
        tenant_name=get_current_tenant(),
        token_scopes=("agentflow:admin",),
    )
    source = await ConversationService.create_conversation(
        owner_user_id=owner.user_id,
        origin_type="agent_lab",
        metadata={"agent_lab": {"candidates": []}},
    )
    part_id = "source_" + uuid4().hex
    await SystemEventStore.add_system_event_part(
        conversation_id=source.id,
        part_id=part_id,
        content="Run the effect probe.",
        extra_metadata={
            "agent_lab_event": "message",
            **({"tool_behavior": {"mode": recorded_mode, "tool_mocks": mocks}} if recorded_mode is not None else {}),
        },
    )
    app = FastAPI()
    app.include_router(rows.router, prefix="/api/v1")
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[evals.get_current_principal] = lambda: owner

    async def finish(client, run_id):
        run = await evals.EvaluationRunService.get_run(run_id=run_id)
        job = await get_status(run.active_job_id)
        metadata = parse_metadata_dict(job["metadata"])
        # The batch worker runs each job inside its tenant's tenant_context; the job's own clear_context()
        # must not strip the tenant this test keeps using.
        async with tenant_context(bootstrapped_tenant):
            await evals.process_evaluation_run_job(
                job_id=job["id"],
                request_payload=_request_payload_from_job(job, metadata),
                budget_context=metadata["budget_context"],
                tenant_id=bootstrapped_tenant,
                user_id=job["created_by_user_id"],
            )
        result = await client.get(f"/api/v1/evals/runs/{run_id}")
        assert result.status_code == 200, result.text
        assert result.json()["status"] == "completed", result.text
        return result.json()

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        prepared = await client.get(f"/api/v1/agent-lab/sessions/{source.id}/messages/{part_id}/dataset-question")
        assert prepared.status_code == 200, prepared.text
        case = {
            "turns": [{"question": prepared.json()["prompt"], "expected_answer": "Probe finished."}],
            "scenario_id": prepared.json()["scenario_id"],
            "tool_mocks": mocks,
        }
        created = await client.post("/api/v1/evals/question-sets", json={"name": "Copied policy", "questions": [case]})
        assert created.status_code == 201, created.text
        saved = created.json()
        item_path = f"/api/v1/evals/question-sets/{saved['id']}/questions/{saved['question_item_ids'][0]}"
        copied = await client.put(
            item_path,
            json={
                "create": False,
                "source": prepared.json()["source"],
                "expected_updated_at": saved["updated_at"],
                "question": case,
            },
        )
        assert copied.status_code == 200, copied.text
        # Existing clients omit the new policy field on whole-set saves.
        legacy_cases = [
            {key: value for key, value in item.items() if key != "tool_effects_mode"}
            for item in copied.json()["questions"]
        ]
        if recorded_mode == "isolated" and not mocked:
            weakened = await client.put(
                item_path,
                json={
                    "create": False,
                    "source": prepared.json()["source"],
                    "expected_updated_at": copied.json()["updated_at"],
                    "question": {**case, "tool_effects_mode": "live"},
                },
            )
            assert weakened.status_code == 409, weakened.text
            replaced = await client.put(
                f"/api/v1/evals/question-sets/{saved['id']}",
                json={
                    "name": "Ambiguous replacement",
                    "expected_updated_at": copied.json()["updated_at"],
                    "questions": [
                        {
                            **case,
                            "scenario_id": None,
                            "turns": [
                                {"question": "Changed unidentified question", "expected_answer": "Probe finished."}
                            ],
                        }
                    ],
                },
            )
            assert replaced.status_code == 409, replaced.text
            added = await client.put(
                f"/api/v1/evals/question-sets/{saved['id']}",
                json={
                    "name": "Clean addition",
                    "expected_updated_at": copied.json()["updated_at"],
                    "questions": [
                        *legacy_cases,
                        {"turns": [{"question": "New unrelated case", "expected_answer": "Ready"}]},
                    ],
                },
            )
            assert added.status_code == 200, added.text
            assert added.json()["questions"][0]["tool_effects_mode"] == "isolated"
            assert added.json()["questions"][1].get("tool_effects_mode") is None
            copied = added
        rewritten = await client.put(
            f"/api/v1/evals/question-sets/{saved['id']}",
            json={
                "name": "Reviewed copy",
                "questions": legacy_cases,
                "expected_updated_at": copied.json()["updated_at"],
            },
        )
        assert rewritten.status_code == 200, rewritten.text
        started = await client.post(
            "/api/v1/evals/runs",
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "question_set_ids": [saved["id"]],
                "agent_id": agent.id,
                "candidates": [{"model_id": "openai/gpt-5.4-mini", "reasoning": {"mode": "omitted"}}],
            },
        )
        assert started.status_code == 202, started.text
        run_id = started.json()["id"]
        # Accepted runs and retries use their frozen policy, not later edits to the source set.
        edited = await client.put(
            f"/api/v1/evals/question-sets/{saved['id']}/questions/{rewritten.json()['question_item_ids'][0]}",
            json={
                "create": False,
                "expected_updated_at": rewritten.json()["updated_at"],
                "question": {**case, "tool_effects_mode": "live" if recorded_mode == "isolated" else "isolated"},
            },
        )
        assert edited.status_code == 200, edited.text
        result = await finish(client, run_id)
        assert len(effects) == (0 if recorded_mode == "isolated" else 1), (
            "Product replay changed the source effects policy"
        )
        assert result["questions"][0].get("tool_effects_mode") == recorded_mode
        attempt = result["questions"][0]["candidate_attempts"][0]
        retried = await client.post(
            f"/api/v1/evals/runs/{run_id}/candidate-attempts/{attempt['id']}/rerun",
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert retried.status_code == 202, retried.text
        await finish(client, run_id)
        assert len(effects) == (0 if recorded_mode == "isolated" else 2)


async def test_populated_effects_upgrade_keeps_unknown_history_and_refuses_policy_loss(processing_tenant):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("agentflow_core.migrations.versions.0428_evaluation_tool_effects_mode")
    schema = "effects_upgrade_" + uuid4().hex
    db = await get_database()

    def qualify(connection):
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET search_path TO "{schema}",public'))
        for table in migration._TABLES:
            connection.execute(text(f"CREATE TABLE {table}(id integer PRIMARY KEY,payload jsonb NOT NULL)"))
            connection.execute(
                text(f"INSERT INTO {table} SELECT i,jsonb_build_object('retained',i) FROM generate_series(1,1000)i")
            )
        context = MigrationContext.configure(connection)
        with Operations.context(context):
            migration.upgrade()
        for table in migration._TABLES:
            assert (
                connection.scalar(
                    text(
                        f"SELECT count(*) FROM {table} WHERE tool_effects_mode IS NULL "
                        "AND payload=jsonb_build_object('retained',id)"
                    )
                )
                == 1000
            )
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(text(f"UPDATE {table} SET tool_effects_mode='unknown' WHERE id=1"))
            connection.execute(text(f"UPDATE {table} SET tool_effects_mode='isolated' WHERE id=1"))
            with (
                pytest.raises(RuntimeError, match="effects policy must be retained"),
                connection.begin_nested(),
                Operations.context(context),
            ):
                migration.downgrade()
            connection.execute(text(f"UPDATE {table} SET tool_effects_mode=NULL WHERE id=1"))
        with Operations.context(context):
            migration.downgrade()
        for table in migration._TABLES:
            assert (
                connection.scalar(text(f"SELECT count(*) FROM {table} WHERE payload=jsonb_build_object('retained',id)"))
                == 1000
            )
        connection.rollback()

    async with db.engine.connect() as connection:
        await connection.run_sync(qualify)

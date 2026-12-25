"""The Save-panel action queues one private comparison, recovers it and follows draft access revocation."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import select

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import evals, skill_draft_preview as api
from agentflow_core.artifacts.artifact_service import ArtifactService, ArtifactStatePermissionError
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.budget import tenant_budget_context
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.migration_models import BatchJob, ConversationGrant, EvaluationRun, SkillModel, ToolModel
from agentflow_core.evals.judge_input import JUDGE_INSTRUCTIONS
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY
from agentflow_core.llm.providers import litellm_transport
from agentflow_core.skills.draft import SkillDraftContent
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.integration.test_agent_lab_durable_dispatch import drain_lane_worker
from tests.integration.test_manager_wait_runtime import _function_call

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.fixture
def preview_registry():
    from agentflow_core.agent_catalog.shared_registry import get_agent_registry, set_agent_registry

    try:
        previous = get_agent_registry()
    except RuntimeError:
        previous = None
    registry = DatabaseBackedRegistry()
    set_agent_registry(registry)
    try:
        yield registry
    finally:
        set_agent_registry(previous)


async def test_public_skill_preview_is_atomic_private_recoverable_and_revocation_follows_every_read(
    funded_agent_runtime,
    preview_registry,
    monkeypatch,
):
    from agentflow_core.bootstrap.tenant_tools import create_tenant_tool_state

    state = funded_agent_runtime
    db = await get_database()
    registry = preview_registry
    await registry.get_agents_by_id([state.agent_id])
    await create_tenant_tool_state().sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        loader_id = await session.scalar(select(ToolModel.id).where(ToolModel.name == "load_skill"))
    await AgentCatalogStore(db).assign_tool_to_agent(state.agent_id, str(loader_id))
    source_owner = canonical_test_user_id("private-skill-source-owner")
    authoring = await ConversationService.create_conversation(
        owner_user_id=source_owner,
        agent_id=state.agent_id,
        title="Private skill authoring",
    )
    grant = await ConversationService.upsert_grant(
        conversation_id=authoring.id,
        grantee_type="user",
        grantee_id=state.owner,
        access_level="editor",
        grant_source="user",
        granted_by_user_id=source_owner,
    )
    definition = SkillDraftContent(
        name="preview-" + uuid4().hex[:12],
        description="Use this skill for the preview question.",
        body="Draft-only instructions: answer Preview answered.",
    )
    artifact = await ArtifactService.create_artifact(
        conversation_id=authoring.id,
        artifact_type="draft_skill",
        content=definition.model_dump(mode="json"),
        created_by_part_id="preview-source",
    )
    principal = authenticated_principal_fixture(
        user_id=state.owner,
        tenant_name=state.tenant,
        token_scopes=("agentflow:admin",),
        runtime_budget_context=tenant_budget_context(state.tenant),
    )
    actor = [principal]
    calls = []

    def is_judge(call) -> bool:
        return JUDGE_INSTRUCTIONS.splitlines()[0] in json.dumps(call["input"])

    async def provider(**kwargs):
        calls.append(kwargs)
        if is_judge(kwargs):
            output = [
                SimpleNamespace(
                    type="response.output_text.delta",
                    output_index=0,
                    delta=json.dumps(
                        {
                            "verdict": "pass",
                            "reason": "Local fixture verdict.",
                            "turns": [{"turn": 1, "verdict": "pass", "reason": "Local fixture verdict."}],
                        }
                    ),
                )
            ]
        elif definition.name in json.dumps(
            [item for item in kwargs["input"] if item.get("role") in {"system", "developer"}]
        ) and not any(item.get("type") == "function_call_output" for item in kwargs["input"]):
            output = _function_call(0, "load_skill", {"skill_name": definition.name})
        else:
            output = [SimpleNamespace(type="response.output_text.delta", output_index=0, delta="Preview answered.")]

        async def chunks():
            response = SimpleNamespace(
                id="resp_" + uuid4().hex,
                status="completed",
                output=[],
                usage=SimpleNamespace(input_tokens=10, output_tokens=5, total_tokens=15),
            )
            yield SimpleNamespace(type="response.created", response=response)
            for event in output:
                yield event
            yield SimpleNamespace(type="response.completed", response=response)

        return chunks()

    monkeypatch.setattr(litellm_transport.litellm, "aresponses", provider)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(api.router, prefix="/api/v1")
    app.include_router(evals.router, prefix="/api/v1")
    app.dependency_overrides[api.get_current_principal] = lambda: actor[0]
    path = f"/api/v1/skills/drafts/{artifact.id}/preview"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        initial = await client.get(path)
        assert initial.status_code == 200 and initial.json()["receipt"] is None
        assert calls == []
        request = {
            "request_id": str(uuid4()),
            "reviewed_definition": definition.model_dump(mode="json"),
            "agent_id": state.agent_id,
            "cases": [
                {"prompt": "Use the preview skill.", "expected_answer": "Preview answered.", "should_trigger": True}
            ],
            "max_cost_usd": "10",
        }
        assert (await client.post(path, json={**request, "max_cost_usd": "0"})).status_code == 422
        changed_review = {**request, "reviewed_definition": {**request["reviewed_definition"], "body": "Another edit"}}
        assert (await client.post(path, json=changed_review)).status_code == 409

        async def fail_enqueue(*args, **kwargs):
            raise RuntimeError("Local queue write failed")

        with monkeypatch.context() as isolated:
            isolated.setattr(EvaluationRunService, "_enqueue_work", staticmethod(fail_enqueue))
            with pytest.raises(RuntimeError, match="Local queue write failed"):
                await client.post(path, json=request)
        assert (await ArtifactReadStore(db).get_artifact(artifact.id)).state.get("preview") is None
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    select(EvaluationRun.id).where(
                        EvaluationRun.agent_configuration["skill_preview"]["source"]["draft_id"].astext == artifact.id
                    )
                )
                is None
            )
        accepted = await asyncio.gather(client.post(path, json=request), client.post(path, json=request))
        assert [response.status_code for response in accepted] == [202, 202], [response.text for response in accepted]
        run_id = accepted[0].json()["receipt"]["run_id"]
        assert accepted[1].json()["receipt"]["run_id"] == run_id and calls == []
        assert (await client.post(path, json={**request, "request_id": str(uuid4())})).status_code == 409
        assert (await client.post(path, json={**request, "max_cost_usd": "0.6"})).status_code == 409
        public = await client.get("/api/v1/evals/runs")
        assert public.status_code == 200 and public.json()["total"] == 0
        async with db.async_session_factory() as session:
            jobs = list(
                await session.scalars(
                    select(BatchJob).where(BatchJob.job_metadata["config"]["run_id"].astext == run_id)
                )
            )
            assert len(jobs) == 1
            assert await session.scalar(select(SkillModel.id).where(SkillModel.name == definition.name)) is None
        # Both candidates share one draft. Publish once outside the settled judge chats.
        with monkeypatch.context() as isolated:
            publish = AsyncMock(wraps=evals.publish_preview)
            isolated.setattr(evals, "publish_preview", publish)
            await drain_lane_worker(state.tenant)
            publish.assert_awaited_once_with(run_id)
        recovered = await client.get(path, params={"request_id": request["request_id"]})
        assert recovered.status_code == 200, recovered.text
        receipt = recovered.json()["receipt"]
        assert receipt["status"] == "completed" and receipt["superseded"] is False, receipt
        assert [(result["candidate_position"], result["triggered"]) for result in receipt["results"]] == [
            (0, False),
            (1, True),
        ]
        assert all(result["quality_verdict"] == "pass" for result in receipt["results"])
        assert len(calls) == 5
        saved = await ArtifactReadStore(db).get_artifact(artifact.id)
        assert saved.state["preview"]["results"] == receipt["results"]
        second_request = {**request, "request_id": str(uuid4())}
        second = await client.post(path, json=second_request)
        assert second.status_code == 202, second.text
        second_id = second.json()["receipt"]["run_id"]
        assert (await client.post(f"/api/v1/evals/runs/{second_id}/cancel")).status_code == 200
        assert (await ArtifactReadStore(db).get_artifact(artifact.id)).state["preview"]["status"] == "cancelled"
        historical = await client.post(path, json=request)
        assert historical.json()["receipt"]["run_id"] == run_id and len(calls) == 5
        capped = await client.post(path, json={**request, "request_id": str(uuid4()), "max_cost_usd": "0.000001"})
        assert capped.status_code == 202, capped.text
        await drain_lane_worker(state.tenant)
        limited = (await client.get(path)).json()["receipt"]
        # Any settled call reaches this cap: only a lane's first call can start before it, and the skill lane needs two.
        capped_calls = calls[5:]
        candidate_calls = [call for call in capped_calls if not is_judge(call)]
        assert 1 <= len(candidate_calls) <= 2
        assert not any(item.get("type") == "function_call_output" for call in candidate_calls for item in call["input"])
        completed = [result for result in limited["results"] if result["status"] == "completed"]
        assert len(capped_calls) - len(candidate_calls) == len(completed), "One judge call per completed attempt"
        assert all(result["quality_verdict"] == "pass" for result in completed), limited
        assert limited["results"][1]["status"] == "failed", limited
        with pytest.raises(ArtifactStatePermissionError):
            await ArtifactService.update_artifact_state_for_user(artifact.id, {"preview": receipt}, state.owner)
        for suffix in ("", "/judge-reviews", "/judge-calibration", "/report"):
            response = await client.get(f"/api/v1/evals/runs/{run_id}{suffix}")
            assert response.status_code == 200, response.text
        run = await EvaluationRunService.get_run(run_id=run_id)
        attempt_id = run.questions[0].candidate_attempts[0].id
        judge_id = run.questions[0].candidate_attempts[0].judge_attempts[0].id
        review_path = f"/api/v1/evals/runs/{run_id}/judge-attempts/{judge_id}/review"
        retry = await client.post(
            f"/api/v1/evals/runs/{run_id}/candidate-attempts/{attempt_id}/rerun",
            headers={"Idempotency-Key": "private-preview-qa-must-not-retry"},
        )
        assert retry.status_code == 409 and calls[5:] == capped_calls
        human = await client.put(review_path, json={"verdict": "fail", "expected_revision": 0})
        assert human.status_code == 200 and human.json()["verdict"] == "fail", human.text
        assert (await client.get(f"/api/v1/evals/runs/{run_id}")).json()["is_skill_preview"] is True
        conversation_ids = [
            attempt.conversation_id for question in run.questions for attempt in question.candidate_attempts
        ]
        conversation_ids += [
            judge.conversation_id
            for question in run.questions
            for attempt in question.candidate_attempts
            for judge in attempt.judge_attempts
        ]
        assert len(set(conversation_ids)) == 4
        for conversation_id in conversation_ids:
            assert await ConversationGrantStore(db).verify_conversation_access(conversation_id, state.owner)
        visible = await ConversationService.list_conversations(
            user_id=state.owner,
            viewer_user_id=state.owner,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
            owner_user_id=EVALUATION_SERVICE_IDENTITY.user_id,
            limit=100,
        )
        assert set(conversation_ids).issubset({item.id for item in visible})
        assert await ConversationService.revoke_grant(authoring.id, grant.id)
        assert (await client.get(path)).status_code == 404
        assert (await client.put(review_path, json={"verdict": "pass", "expected_revision": 1})).status_code == 404
        for suffix in ("", "/judge-reviews", "/judge-calibration", "/report"):
            assert (await client.get(f"/api/v1/evals/runs/{run_id}{suffix}")).status_code == 404
        for conversation_id in conversation_ids:
            assert not await ConversationGrantStore(db).verify_conversation_access(conversation_id, state.owner)
        visible = await ConversationService.list_conversations(
            user_id=state.owner,
            viewer_user_id=state.owner,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
            owner_user_id=EVALUATION_SERVICE_IDENTITY.user_id,
            limit=100,
        )
        assert not {item.id for item in visible} & set(conversation_ids)
        async with db.async_session_factory() as session:
            assert not list(
                await session.scalars(
                    select(ConversationGrant.id).where(
                        ConversationGrant.conversation_id.in_(conversation_ids),
                        ConversationGrant.grantee_type == "tenant",
                    )
                )
            )

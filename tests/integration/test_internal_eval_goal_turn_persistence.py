"""Durable goal-turn persistence through the internal eval endpoint.

These two tests drive the real `/internal/evals/{agent_id}/goal-turn` endpoint
against a live PostgreSQL tenant database. What they protect is persistence
itself — a wait that survives the request that armed it, and a review artifact
that exists before the goal is parked on it — so there is no seam at which they
could be rewritten without a database and still assert the same contract. They
live under `tests/integration` because that is the tier whose gate declares a
Postgres prerequisite; the remaining `/internal/evals` contract, auth, and
payload-validation tests stay in
`tests/component/endpoints/test_internal_eval_endpoint.py`.

Both tests bootstrap the tenant themselves, so a migrated (`alembic upgrade
head`) database is the only prerequisite — they do not depend on a previously
seeded system catalog or on sibling test ordering.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.endpoints import conversation_goals, conversations, execution as execution_routes, internal_evals
from app.endpoints.conversation_principal import resolve_conversation_principal
from app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_SCOPE,
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.internal_evals import EvalGoalTurnResponse
from config import settings as config_settings
from framework.agents.goal_turn_contract import goal_turn_is_declared
from framework.artifacts.artifact_service import ArtifactService
from framework.batch import job_store
from framework.batch.goal_timer_jobs import GOAL_TIMER_OPERATION, goal_timer_job_id
from framework.batch.job_store import get_status
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.catalog.agent_definition_store import AgentDefinitionStore
from framework.database.connection import get_database
from framework.goal_runs.goal_service import GoalService
from framework.goals import feature_policy
from framework.job_control.job_metadata import parse_metadata_dict
from framework.utils import redis_pool
from framework.utils.principal_ref import PrincipalRef
from framework.utils.service_registry import ServiceRegistry
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.utils.mock_services import MockLLMService
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [pytest.mark.integration, pytest.mark.database]
_CONFIGURED_REDIS_URL = os.getenv("REDIS_URL")


@pytest.fixture(autouse=True)
async def _use_real_redis(clean_test_environment: None, monkeypatch: pytest.MonkeyPatch):
    """Restore the Redis dependency that detached continuation callbacks require.

    The global test fixture deliberately disables Redis for ordinary tests to
    prevent process-external state from leaking between cases. This endpoint
    test owns the real cross-request callback contract, so it must opt back in
    explicitly rather than silently exercising the no-delivery path.
    """
    if not _CONFIGURED_REDIS_URL:
        pytest.fail("REDIS_URL is required for durable goal continuation integration tests")
    monkeypatch.setenv("REDIS_URL", _CONFIGURED_REDIS_URL)
    monkeypatch.setattr(config_settings.settings, "REDIS_URL", _CONFIGURED_REDIS_URL)
    await redis_pool.close_shared_redis()
    yield
    await redis_pool.close_shared_redis()


async def _machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="contoso-api-client@clients",
        kind="service",
    )
    principal = authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name=os.environ["TENANT"],
        name="contoso-api",
        auth0_client_id="contoso-api-client",
        token_scopes=[MACHINE_CONVERSATIONS_SCOPE, MACHINE_EVAL_CHAT_SCOPE, MACHINE_EVAL_AGENTS_SCOPE],
    )
    # The test app replaces authentication itself, so retain the context binding
    # that the real auth dependency performs before execution reads its principal.
    set_full_context_fixture(
        bearer_token=None,
        tenant_id=principal.tenant_name,
        user_id=principal.user_id,
        auth_principal=principal,
    )
    return principal


def _build_goal_eval_app() -> FastAPI:
    app = FastAPI()
    app.include_router(execution_routes.internal_router)
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = _machine_principal
    app.dependency_overrides[resolve_conversation_principal] = _machine_principal
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    return app


async def test_internal_eval_goal_turn_persists_real_wait_and_runs_continuation_turn(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feature_policy,
        "GOAL_FEATURE_TENANT_ALLOWLIST",
        frozenset({"contoso", os.environ["TENANT"]}),
    )
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(conversations, "get_active_agent_catalog_entry", AsyncMock(return_value=agent))

    delay_call = SimpleNamespace(
        id="eval_delay_call",
        function=SimpleNamespace(
            name="delay",
            arguments=json.dumps(
                {
                    "purpose": "Wait briefly before checking the renewal again.",
                    "duration_value": 1,
                    "duration_unit": "seconds",
                }
            ),
        ),
    )

    class ScriptedGoalLLM(MockLLMService):
        def __init__(self) -> None:
            super().__init__()
            self.delay_issued = False

        def _get_intelligent_response(self, messages, tools):
            tool_names = {tool["function"]["name"] for tool in tools}
            if "delay" not in tool_names:
                return "{}", None
            continuation_turn = any(
                message.get("role") == "user"
                and "durable wake requested continuation" in str(message.get("content")).lower()
                for message in messages
            )
            if continuation_turn:
                return "The delay fired and I resumed the goal for review.", None
            if not self.delay_issued:
                self.delay_issued = True
                return None, [delay_call]
            return "I set a durable delay for the next renewal check.", None

    ServiceRegistry.register("llm_service", ScriptedGoalLLM())
    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", lambda _tenant_name: None)

    app = _build_goal_eval_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        conversation_response = await client.post(
            "/api/v1/conversations",
            json={
                "agent_id": agent.id,
                "title": "Prepare the next Acme renewal step",
                "origin_type": "system_chat",
            },
        )
        assert conversation_response.status_code == 200, conversation_response.text
        conversation_id = conversation_response.json()["conversation"]["id"]

        seed_path = f"/internal/evals/conversations/{conversation_id}/goal"
        seed = {
            "objective": f"Prepare the next Acme renewal step {RealTestDataFactory.create_unique_id('eval')}.",
            "autonomy": "autonomous",
            "criteria": [{"title": "The next step is ready for review."}],
        }
        assert (await client.post(seed_path, json=seed)).status_code == 422
        unknown = await client.post(seed_path, json=seed, headers={"X-AgentFlow-Eval-Environment": "unknown"})
        assert unknown.status_code == 422
        assert await GoalService.get_latest_conversation_goal(conversation_id) is None
        goal_response = await client.post(seed_path, headers={"X-AgentFlow-Eval-Environment": "generic"}, json=seed)
        assert goal_response.status_code == 201, goal_response.text
        assert goal_response.json()["goal"]["autonomy"] == "autonomous"

        start_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Environment": "generic"},
            json={
                "trigger": "start",
                "conversation_id": conversation_id,
            },
        )

    assert start_response.status_code == 200, start_response.text
    start = EvalGoalTurnResponse.model_validate(start_response.json())

    assert start.goal.goal.status == "waiting"
    active = [continuation for continuation in start.continuations if continuation.status == "active"]
    assert len(active) == 1
    continuation = active[0]
    assert continuation.wait_kind == "delay"
    assert continuation.workflow_id is None
    assert continuation.workflow_run_id is None

    timer_job_id = goal_timer_job_id(continuation.id, "delay")
    timer_job = await get_status(timer_job_id)
    assert timer_job is not None
    assert timer_job["status"] == "queued"
    timer_metadata = parse_metadata_dict(timer_job["metadata"])
    assert timer_metadata is not None
    assert timer_metadata["operation"] == GOAL_TIMER_OPERATION
    assert timer_metadata["config"] == {
        "background_auth_mode": "internal_proxy",
        "conversation_id": start.conversation_id,
        "goal_id": start.goal.goal.id,
        "continuation_id": continuation.id,
        "branch_id": "delay",
        "wake_reason": "timer_fired",
        "wake_payload": {
            "branch_id": "delay",
            "purpose": "Wait briefly before checking the renewal again.",
        },
    }

    events = await internal_evals.GoalService.list_recent_events(start.goal.goal.id, limit=20)
    wait_checkpoints = [
        event for event in events if event.event_type == "checkpointed" and event.payload.get("outcome") == "wait"
    ]
    assert len(wait_checkpoints) == 1
    declaration = await goal_turn_is_declared(start.goal.goal.id)
    assert declaration.declared is True
    assert declaration.reason == "active_continuation"

    async with db.async_session_factory() as session:
        generation = (
            await session.execute(text("SELECT claim_generation FROM batch_jobs WHERE id = :id"), {"id": timer_job_id})
        ).scalar_one()
    # Claiming uses the database clock. Keep the real generation-fenced queue transition instead of patching
    # Python time, which cannot make a PostgreSQL deadline due.
    assert await job_store.defer_queued_job_if_generation(
        job_id=timer_job_id, claim_generation=generation, delay_seconds=60
    )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        early_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Environment": "generic"},
            json={"trigger": "timer", "conversation_id": start.conversation_id, "branch_id": "delay"},
        )
        assert early_response.status_code == 409
        assert early_response.json()["detail"] == "Goal timer is not due or was claimed concurrently."

        async with db.async_session_factory() as session, session.begin():
            scheduled = await session.execute(
                text(
                    "UPDATE batch_jobs SET run_after=statement_timestamp() "
                    "WHERE id=:id AND status='queued' AND claim_generation=:generation RETURNING id"
                ),
                {"id": timer_job_id, "generation": generation},
            )
            assert scheduled.scalar_one() == timer_job_id
        resumed_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Environment": "generic"},
            json={
                "trigger": "timer",
                "conversation_id": start.conversation_id,
                "branch_id": "delay",
            },
        )

    assert resumed_response.status_code == 200, resumed_response.text
    resumed = EvalGoalTurnResponse.model_validate(resumed_response.json())

    assert resumed.conversation_run_id != start.conversation_run_id
    assert resumed.goal.goal.status == "waiting"
    assert any(part.part_type == "agent_text" and "resumed the goal" in part.content for part in resumed.transcript)
    completed = [item for item in resumed.continuations if item.id == continuation.id]
    assert len(completed) == 1
    assert completed[0].status == "completed"
    completed_timer_job = await get_status(timer_job_id)
    assert completed_timer_job is not None
    assert completed_timer_job["status"] == "completed"


async def test_internal_eval_goal_turn_creates_review_artifact_before_arming_wait(
    requires_database: str,  # noqa: ARG001 - prerequisite gate
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_runtime_catalog_modules()
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(conversations, "get_active_agent_catalog_entry", AsyncMock(return_value=agent))

    draft_content = {
        "to": "renewal@example.test",
        "subject": "Renewal follow-up",
        "body": "Please review the renewal follow-up before sending it.",
    }

    class ScriptedReviewLLM(MockLLMService):
        def __init__(self) -> None:
            super().__init__()
            self.created_artifact_id: str | None = None
            self.create_issued = False
            self.wait_issued = False

        def _get_intelligent_response(self, messages, tools):
            tool_names = {tool["function"]["name"] for tool in tools}
            assert "create_artifact" in tool_names
            assert "wait_for_artifact_response" in tool_names

            for message in reversed(messages):
                if message.get("role") != "tool" or message.get("name") != "create_artifact":
                    continue
                result = json.loads(message["content"])
                self.created_artifact_id = result["artifact_ids"][0]
                break

            if not self.create_issued:
                self.create_issued = True
                return None, [
                    SimpleNamespace(
                        id="eval_create_review_artifact",
                        function=SimpleNamespace(
                            name="create_artifact",
                            arguments=json.dumps(
                                {
                                    "artifact_type": "draft_email",
                                    "content": draft_content,
                                }
                            ),
                        ),
                    )
                ]
            if not self.wait_issued:
                assert self.created_artifact_id is not None
                self.wait_issued = True
                return None, [
                    SimpleNamespace(
                        id="eval_wait_for_review",
                        function=SimpleNamespace(
                            name="wait_for_artifact_response",
                            arguments=json.dumps(
                                {
                                    "artifact_id": self.created_artifact_id,
                                    "summary": "Review the renewal follow-up email draft and send or request edits.",
                                }
                            ),
                        ),
                    )
                ]
            assert self.created_artifact_id is not None
            return f'Email draft ready: <artifact ref="{self.created_artifact_id}" />', None

    scripted_llm = ScriptedReviewLLM()
    ServiceRegistry.register("llm_service", scripted_llm)
    monkeypatch.setattr(conversation_goals, "require_goal_feature_enabled", lambda _tenant_name: None)

    app = _build_goal_eval_app()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        conversation_response = await client.post(
            "/api/v1/conversations",
            json={
                "agent_id": agent.id,
                "title": "Prepare a supervised renewal follow-up",
                "origin_type": "system_chat",
            },
        )
        assert conversation_response.status_code == 200, conversation_response.text
        conversation_id = conversation_response.json()["conversation"]["id"]

        goal_response = await client.post(
            f"/api/v1/conversations/{conversation_id}/goal",
            headers={"X-AgentFlow-Eval-Environment": "generic"},
            json={
                "objective": "Prepare one renewal follow-up email draft for review.",
                "criteria": [{"title": "The user reviewed the email draft."}],
            },
        )
        assert goal_response.status_code == 201, goal_response.text

        start_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Environment": "generic"},
            json={"trigger": "start", "conversation_id": conversation_id},
        )
        overview_response = await client.get(f"/api/v1/conversations/{conversation_id}/goal")
        timeline_response = await client.get(f"/api/v1/conversations/{conversation_id}/timeline")

    assert start_response.status_code == 200, start_response.text
    assert overview_response.status_code == 200, overview_response.text
    assert timeline_response.status_code == 200, timeline_response.text
    start = EvalGoalTurnResponse.model_validate(start_response.json())
    overview = overview_response.json()
    timeline = timeline_response.json()
    assert scripted_llm.created_artifact_id is not None
    artifact = await ArtifactService.get_artifact(scripted_llm.created_artifact_id)
    assert artifact is not None
    assert artifact.conversation_id == conversation_id
    assert artifact.artifact_type == "draft_email"
    assert {field: artifact.content[field] for field in draft_content} == draft_content
    assert start.goal.goal.status == "waiting"
    assert start.goal.goal.extra_metadata["waiting_on_artifact"] == {
        "artifact_id": artifact.id,
        "artifact_type": "draft_email",
        "goal_version": start.goal.goal.version,
        "summary": "Review the renewal follow-up email draft and send or request edits.",
    }
    assert any(part.part_type == "agent_text" and f'id="{artifact.id}"' in part.content for part in start.transcript)
    assert overview["goal"]["status"] == "waiting"
    assert overview["attention"]["kind"] == "needs_review"
    review_events = [event for event in overview["timeline"] if event["source_event_id"] == f"artifact:{artifact.id}"]
    assert len(review_events) == 1
    assert review_events[0]["outcome"] == "ask_user"
    assert review_events[0]["to_status"] == "waiting"
    review_markers = [
        marker
        for marker in timeline["markers"]
        if marker["source_type"] == "artifact" and marker["source_id"] == artifact.id
    ]
    assert len(review_markers) == 1
    assert review_markers[0]["kind"] == "needs_review"
    assert review_markers[0]["state"] == "active"
    assert review_markers[0]["value"]["artifact_type"] == "draft_email"

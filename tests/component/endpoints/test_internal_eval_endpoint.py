from __future__ import annotations

import asyncio
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
import pytest

from app.endpoints import conversations, execution, internal_evals
from app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_SCOPE,
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.internal_evals import (
    EvalGoalContinuationTurnRequest,
    EvalGoalTurnResponse,
)
from framework.batch.job_store import get_status, parse_metadata_dict
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.connection import get_database
from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.identity.principal import PrincipalRef
from framework.services import ServiceRegistry, goal_turn_review
from framework.services.artifact_service import ArtifactService
from framework.services.goal_service import GoalContinuationRequestRecord
from framework.services.goal_timer_jobs import GOAL_TIMER_OPERATION, goal_timer_job_id
from framework.services.goal_turn_contract import goal_turn_is_declared
from framework.services.goal_wake import WakeReason
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.mock_services import MockLLMService
from tests.utils.real_data_factory import RealTestDataFactory


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(execution.internal_router)
    return app


def _build_goal_eval_app() -> FastAPI:
    app = _build_test_app()
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = _machine_principal
    return app


async def _machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="syncly-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="syncly",
        name="syncly-api",
        auth0_client_id="syncly-api-client",
        token_scopes=[MACHINE_CONVERSATIONS_SCOPE, MACHINE_EVAL_CHAT_SCOPE, MACHINE_EVAL_AGENTS_SCOPE],
    )


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="syncly",
        name="Example User",
        principal_type="user",
    )


def test_internal_eval_chat_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    chat_mock = AsyncMock(return_value={"events": [{"type": "end"}]})
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        json={
            "message": "Run this eval turn",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "stream": False,
            "verbose": True,
        },
    )

    assert response.status_code == 200
    assert response.json() == {"events": [{"type": "end"}]}
    chat_mock.assert_awaited_once()
    kwargs = chat_mock.await_args.kwargs
    assert kwargs["id"] == "agent-123"
    assert kwargs["current_user"].principal_type == "machine"
    assert kwargs["eval_fixture_set"] is None


def test_internal_eval_chat_accepts_core_fixture_header(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
        json={"message": "fixture turn", "message_id": "msg-fixture-core", "stream": False},
    )

    assert response.status_code == 200
    assert chat_mock.await_args.kwargs["eval_fixture_set"] == "core"


def test_internal_eval_chat_accepts_validated_fixture_header(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        headers={"X-AgentFlow-Eval-Fixture-Set": "demo"},
        json={"message": "fixture turn", "message_id": "msg-fixture", "stream": False},
    )

    assert response.status_code == 200
    assert chat_mock.await_args.kwargs["eval_fixture_set"] == "demo"


def test_internal_eval_chat_rejects_unknown_fixture_header(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        headers={"X-AgentFlow-Eval-Fixture-Set": "unknown"},
        json={"message": "fixture turn", "message_id": "msg-fixture-bad", "stream": False},
    )

    assert response.status_code == 422
    chat_mock.assert_not_awaited()


def test_fixture_header_is_ignored_outside_internal_eval_route(monkeypatch):
    app = FastAPI()
    app.include_router(execution.router)
    app.dependency_overrides[execution.get_current_principal] = _user_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(execution, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/agent/agent-123/chat",
        headers={"X-AgentFlow-Eval-Fixture-Set": "demo"},
        json={"message": "normal turn", "message_id": "msg-normal", "stream": False},
    )

    assert response.status_code == 200
    assert "eval_fixture_set" not in chat_mock.await_args.kwargs


def test_internal_eval_chat_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _user_principal
    client = TestClient(app)

    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "_chat_with_agent_impl", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        json={
            "message": "Run this eval turn",
            "conversation_id": "conv-123",
            "message_id": "msg-123",
            "stream": False,
            "verbose": True,
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Internal eval chat endpoint requires a machine principal."}
    chat_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("principal_factory", "headers", "expected_status"),
    [
        (_user_principal, {"X-AgentFlow-Eval-Fixture-Set": "core"}, 403),
        (_machine_principal, {}, 400),
    ],
)
def test_internal_eval_goal_turn_requires_machine_fixture_context(
    monkeypatch,
    principal_factory,
    headers,
    expected_status,
) -> None:
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = principal_factory
    client = TestClient(app)
    get_conversation = AsyncMock()
    monkeypatch.setattr(internal_evals.ConversationService, "get_conversation", get_conversation)

    response = client.post(
        "/internal/evals/agent-123/goal-turn",
        headers=headers,
        json={
            "trigger": "start",
            "conversation_id": RealTestDataFactory.create_unique_id("conv"),
        },
    )

    assert response.status_code == expected_status
    get_conversation.assert_not_awaited()


@pytest.mark.parametrize(
    "payload",
    [
        {
            "trigger": "start",
            "conversation_id": "conv-123",
            "goal": {"objective": "Prepare the next useful step for the Acme renewal."},
        },
        {
            "trigger": "continuation",
            "conversation_id": "conv-123",
            "continuation": {
                "actor_id": "caller-selected-workflow-instance",
                "idempotency_key": "wake-123",
            },
        },
    ],
)
def test_internal_eval_goal_turn_rejects_invalid_payload(monkeypatch, payload: dict[str, object]) -> None:
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)
    get_conversation = AsyncMock()
    monkeypatch.setattr(internal_evals.ConversationService, "get_conversation", get_conversation)

    response = client.post(
        "/internal/evals/agent-123/goal-turn",
        headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
        json=payload,
    )

    assert response.status_code == 422
    get_conversation.assert_not_awaited()


@pytest.mark.database
async def test_internal_eval_goal_turn_persists_real_wait_and_runs_continuation_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_runtime_catalog_modules()
    monkeypatch.setattr(goal_turn_review, "GOAL_JUDGE_MODE", "off")
    db = await get_database()
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(conversations, "get_agent_by_id", AsyncMock(return_value=agent))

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
    monkeypatch.setattr(conversations, "_require_goal_feature_tenant", lambda _principal: None)

    app = _build_goal_eval_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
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

        goal_response = await client.post(
            f"/api/v1/conversations/{conversation_id}/goal",
            headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
            json={
                "objective": (f"Prepare the next Acme renewal step {RealTestDataFactory.create_unique_id('eval')}."),
                "autonomy": "autonomous",
                "criteria": [{"title": "The next step is ready for review."}],
            },
        )
        assert goal_response.status_code == 201, goal_response.text
        assert goal_response.json()["goal"]["autonomy"] == "autonomous"

        start_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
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

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        early_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
            json={"trigger": "timer", "conversation_id": start.conversation_id, "branch_id": "delay"},
        )
        assert early_response.status_code == 409
        assert early_response.json()["detail"] == "Goal timer is not due or was claimed concurrently."

        await asyncio.sleep(1.1)
        resumed_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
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


@pytest.mark.database
async def test_internal_eval_goal_turn_creates_review_artifact_before_arming_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    register_runtime_catalog_modules()
    monkeypatch.setattr(goal_turn_review, "GOAL_JUDGE_MODE", "off")
    db = await get_database()
    await bootstrap_tenant(db)
    agent = await db.get_agent_by_name("MainAgent")
    assert agent is not None
    monkeypatch.setattr(conversations, "get_agent_by_id", AsyncMock(return_value=agent))

    draft_content = {
        "name": "renewal-follow-up",
        "description": "Guide an agent through preparing a supervised renewal follow-up.",
        "body": "Confirm the recipient, summarize the renewal context, and prepare the next useful step.",
        "tags": ["renewal"],
        "required_tools": [],
        "files": {},
    }

    class ScriptedReviewLLM(MockLLMService):
        def __init__(self) -> None:
            super().__init__()
            self.created_artifact_id: str | None = None
            self.create_issued = False
            self.wait_issued = False

        def _get_intelligent_response(self, messages, tools):
            tool_names = {tool["function"]["name"] for tool in tools}
            assert "create_artifact_for_review" in tool_names
            assert "wait_for_artifact_response" in tool_names

            for message in reversed(messages):
                if message.get("role") != "tool" or message.get("name") != "create_artifact_for_review":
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
                            name="create_artifact_for_review",
                            arguments=json.dumps(
                                {
                                    "artifact_type": "draft_skill",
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
                                    "summary": "Review the renewal follow-up skill draft and approve or request edits.",
                                }
                            ),
                        ),
                    )
                ]
            assert self.created_artifact_id is not None
            return f'Skill draft ready: <artifact ref="{self.created_artifact_id}" />', None

    scripted_llm = ScriptedReviewLLM()
    ServiceRegistry.register("llm_service", scripted_llm)
    monkeypatch.setattr(conversations, "_require_goal_feature_tenant", lambda _principal: None)

    app = _build_goal_eval_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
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
            headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
            json={
                "objective": "Prepare one renewal follow-up skill draft for review.",
                "criteria": [{"title": "The user reviewed the skill draft."}],
            },
        )
        assert goal_response.status_code == 201, goal_response.text

        start_response = await client.post(
            f"/internal/evals/{agent.id}/goal-turn",
            headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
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
    assert artifact.artifact_type == "draft_skill"
    assert {field: artifact.content[field] for field in draft_content} == draft_content
    assert start.goal.goal.status == "waiting"
    assert start.goal.goal.extra_metadata["waiting_on_artifact"] == {
        "artifact_id": artifact.id,
        "artifact_type": "draft_skill",
        "goal_version": start.goal.goal.version,
        "summary": "Review the renewal follow-up skill draft and approve or request edits.",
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
    assert review_markers[0]["value"]["artifact_type"] == "draft_skill"


@pytest.mark.asyncio
async def test_internal_eval_goal_turn_passes_recorded_callback_to_continuation_driver(monkeypatch) -> None:
    principal = await _machine_principal()
    now = datetime(2026, 7, 30, 12, 0, 0)
    goal_id = RealTestDataFactory.create_unique_id("goal")
    conversation_id = RealTestDataFactory.create_unique_id("conv")
    snapshot = GoalSnapshot(
        goal=GoalRunData(
            id=goal_id,
            conversation_id=conversation_id,
            objective="Prepare the next useful step for the Acme renewal.",
            status="waiting",
            version=2,
            created_by_user_id=principal.user_id,
            created_at=now,
            updated_at=now,
        )
    )
    continuation = GoalContinuationData(
        id=RealTestDataFactory.create_unique_id("gcont"),
        goal_id=snapshot.goal.id,
        conversation_id=snapshot.goal.conversation_id,
        goal_version=2,
        status="active",
        summary="Wait for the renewal owner to review the next step.",
        wait_kind="delay",
        workflow_id=RealTestDataFactory.create_unique_id("journey"),
        workflow_run_id=RealTestDataFactory.create_unique_id("instance"),
        created_at=now,
        updated_at=now,
    )
    assert continuation.workflow_run_id is not None
    record = GoalContinuationRequestRecord(
        snapshot=snapshot,
        continuation_id=continuation.id,
        idempotency_key=RealTestDataFactory.create_unique_id("event"),
        event_type="continuation_requested",
        actor_type="workflow",
        actor_id=continuation.workflow_run_id,
        continuation_status="completed",
    )
    root_call_id = internal_evals.goal_wake_follow_up_call_id(record)
    run = SimpleNamespace(id=RealTestDataFactory.create_unique_id("run"))

    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_conversation",
        AsyncMock(
            return_value=SimpleNamespace(
                id=snapshot.goal.conversation_id,
                owner_user_id=principal.user_id,
                agent_id="agent-123",
            )
        ),
    )
    monkeypatch.setattr(internal_evals.GoalService, "get_active_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(
        internal_evals.GoalService,
        "list_continuations",
        AsyncMock(side_effect=[[continuation], []]),
    )
    record_callback = AsyncMock(return_value=record)
    monkeypatch.setattr(internal_evals.GoalService, "record_continuation_request", record_callback)
    run_driver = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(internal_evals, "run_goal_wake_follow_up", run_driver)
    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_run_by_root_call_id",
        AsyncMock(return_value=run),
    )
    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_conversation_parts",
        AsyncMock(return_value=[]),
    )

    response = await internal_evals.run_goal_turn_internal(
        request=EvalGoalContinuationTurnRequest(
            trigger="continuation",
            conversation_id=snapshot.goal.conversation_id,
            continuation={
                "idempotency_key": record.idempotency_key,
                "summary": "The renewal owner replied.",
            },
        ),
        id="agent-123",
        current_principal=principal,
        fixture_set="core",
    )

    assert response.root_call_id == root_call_id
    callback_payload = record_callback.await_args.args[1]
    assert record_callback.await_args.kwargs == {
        "goal_id": snapshot.goal.id,
        "wake_reason": WakeReason.EVENT_FIRED,
    }
    assert callback_payload.actor_id == continuation.workflow_run_id
    assert callback_payload.idempotency_key == record.idempotency_key
    assert callback_payload.summary == "The renewal owner replied."
    run_driver.assert_awaited_once_with(record)


class _FakeAgent:
    def __init__(self, name: str, label: str | None = None) -> None:
        self.name = name
        self.label = label


class _FakeRegistry:
    def __init__(self, *, child_ids: set[str] | None = None) -> None:
        self.child_ids = child_ids or set()
        self.exclude_active_sub_agents: bool | None = None

    async def list_active_agents(self, include_system_agents: bool = False):
        assert include_system_agents is True
        return [SimpleNamespace(id="agent-1"), SimpleNamespace(id="agent-2")]

    async def get_agents_by_id(
        self,
        agent_ids,
        use_cache: bool = True,
        *,
        exclude_active_sub_agents: bool = False,
    ):
        assert use_cache is True
        self.exclude_active_sub_agents = exclude_active_sub_agents
        agents = {
            "agent-1": _FakeAgent("MainAgent", "Main"),
            "agent-2": _FakeAgent("ResearchAgent", "Research"),
        }
        if exclude_active_sub_agents:
            agents = {agent_id: agent for agent_id, agent in agents.items() if agent_id not in self.child_ids}
        return SimpleNamespace(
            agents_by_id={agent_id: agents[agent_id] for agent_id in agent_ids if agent_id in agents},
            errors_by_id={},
        )


def test_internal_eval_agents_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    registry = _FakeRegistry()
    monkeypatch.setattr(internal_evals, "get_agent_registry", lambda: registry)

    monkeypatch.setattr(
        internal_evals,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={}),
    )

    response = client.get("/internal/evals/agents")

    assert response.status_code == 200
    assert response.json() == {
        "agents": [
            {"id": "agent-1", "name": "MainAgent", "display_name": "Main Agent"},
            {"id": "agent-2", "name": "ResearchAgent", "display_name": "Research Agent"},
        ]
    }
    assert registry.exclude_active_sub_agents is True


def test_internal_eval_agents_excludes_subagents_by_default(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    registry = _FakeRegistry(child_ids={"agent-2"})
    monkeypatch.setattr(internal_evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(
        internal_evals,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={}),
    )

    response = client.get("/internal/evals/agents")

    assert response.status_code == 200
    assert response.json() == {"agents": [{"id": "agent-1", "name": "MainAgent", "display_name": "Main Agent"}]}
    assert registry.exclude_active_sub_agents is True


def test_internal_eval_agents_include_subagents_when_requested(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    registry = _FakeRegistry(child_ids={"agent-2"})
    monkeypatch.setattr(internal_evals, "get_agent_registry", lambda: registry)
    monkeypatch.setattr(
        internal_evals,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={"MainAgent": "Atlas"}),
    )

    response = client.get("/internal/evals/agents?include_subagents=true")

    assert response.status_code == 200
    # The MainAgent override is applied; ResearchAgent falls through to
    # the decorator label.
    assert response.json() == {
        "agents": [
            {"id": "agent-1", "name": "MainAgent", "display_name": "Atlas"},
            {"id": "agent-2", "name": "ResearchAgent", "display_name": "Research Agent"},
        ]
    }
    assert registry.exclude_active_sub_agents is False


def test_internal_eval_agents_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _user_principal
    client = TestClient(app)

    monkeypatch.setattr(internal_evals, "get_agent_registry", lambda: _FakeRegistry())

    response = client.get("/internal/evals/agents")

    assert response.status_code == 403
    assert response.json() == {"detail": "Internal eval agents endpoint requires a machine principal."}


def test_internal_eval_run_context_returns_guardrails(monkeypatch):
    from datetime import UTC, datetime

    from framework.database.base import ConversationRunData

    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    run = ConversationRunData(
        id="run_abc123",
        conversation_id="conv_123",
        status="cancelled",
        started_at=datetime.now(tz=UTC),
        updated_at=datetime.now(tz=UTC),
        metadata={
            "guardrails": {
                "evaluations": {
                    "prompt:background": {
                        "status": "blocked",
                        "label": "sensitive_email_content_request",
                        "triggered_guardrail_ids": ["pii_detection"],
                    }
                }
            }
        },
    )
    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_run",
        AsyncMock(return_value=run),
    )

    response = client.get("/internal/evals/runs/run_abc123")

    assert response.status_code == 200
    assert response.json() == {
        "id": "run_abc123",
        "conversation_id": "conv_123",
        "status": "cancelled",
        "guardrails": {
            "evaluations": {
                "prompt:background": {
                    "status": "blocked",
                    "label": "sensitive_email_content_request",
                    "triggered_guardrail_ids": ["pii_detection"],
                }
            }
        },
    }


def test_internal_eval_run_context_404_when_missing(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_run",
        AsyncMock(return_value=None),
    )

    response = client.get("/internal/evals/runs/run_missing")

    assert response.status_code == 404

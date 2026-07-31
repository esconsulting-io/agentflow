from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import execution, internal_evals
from app.endpoints.principal_guards import MACHINE_EVAL_AGENTS_SCOPE, MACHINE_EVAL_CHAT_SCOPE
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.internal_evals import EvalGoalContinuationTurnRequest
from framework.database.base import ConversationPartData
from framework.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from framework.identity.principal import PrincipalRef
from framework.prompts.runtime_block_names import GOAL_MODE_PROMPT_BLOCK_NAME
from framework.services.goal_checkpoint_controller import GoalCheckpointRunResult
from framework.services.goal_service import GoalContinuationRequestRecord
from framework.services.goal_start_follow_up import goal_start_follow_up_call_id, goal_start_follow_up_part_id
from framework.services.root_agent_follow_up_service import AgentFollowUpResult
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(execution.internal_router)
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
        token_scopes=[MACHINE_EVAL_CHAT_SCOPE, MACHINE_EVAL_AGENTS_SCOPE],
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
    create_conversation = AsyncMock()
    monkeypatch.setattr(internal_evals.ConversationService, "create_conversation", create_conversation)

    response = client.post(
        "/internal/evals/agent-123/goal-turn",
        headers=headers,
        json={
            "trigger": "start",
            "goal": {"objective": "Prepare the next useful step for the Acme renewal."},
        },
    )

    assert response.status_code == expected_status
    create_conversation.assert_not_awaited()


def test_internal_eval_goal_turn_rejects_mismatched_trigger_payload(monkeypatch) -> None:
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)
    create_conversation = AsyncMock()
    monkeypatch.setattr(internal_evals.ConversationService, "create_conversation", create_conversation)

    response = client.post(
        "/internal/evals/agent-123/goal-turn",
        headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
        json={
            "trigger": "start",
            "conversation_id": RealTestDataFactory.create_unique_id("conv"),
            "goal": {"objective": "Prepare the next useful step for the Acme renewal."},
        },
    )

    assert response.status_code == 422
    create_conversation.assert_not_awaited()


def test_internal_eval_goal_turn_runs_real_start_driver_and_returns_durable_state(monkeypatch):
    from framework.services import goal_start_follow_up

    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _machine_principal
    client = TestClient(app)

    created_at = datetime(2026, 7, 30, 12, 0, 0)
    goal_id = RealTestDataFactory.create_unique_id("goal")
    conversation_id = RealTestDataFactory.create_unique_id("conv")
    run_id = RealTestDataFactory.create_unique_id("run")
    created_snapshot = GoalSnapshot(
        goal=GoalRunData(
            id=goal_id,
            conversation_id=conversation_id,
            objective="Prepare the next useful step for the Acme renewal.",
            status="in_progress",
            version=1,
            created_by_user_id=canonical_test_user_id("svc|syncly-api-client"),
            created_at=created_at,
            updated_at=created_at,
        )
    )
    waiting_snapshot = created_snapshot.model_copy(
        update={"goal": created_snapshot.goal.model_copy(update={"status": "waiting", "version": 2})}
    )
    root_call_id = goal_start_follow_up_call_id(created_snapshot.goal.id)
    run = SimpleNamespace(id=run_id, root_call_id=root_call_id)
    captured_context = {}

    async def capture_follow_up(**kwargs):
        captured_context["request_context"] = kwargs["run_kwargs"]["request_context"]
        return AgentFollowUpResult(
            seed_part_id=goal_start_follow_up_part_id(created_snapshot.goal.id),
            skipped=False,
            root_call_id=root_call_id,
        )

    monkeypatch.setattr(
        internal_evals.ConversationService,
        "create_conversation",
        AsyncMock(
            return_value=SimpleNamespace(
                id=created_snapshot.goal.conversation_id,
                owner_user_id=created_snapshot.goal.created_by_user_id,
                agent_id="agent-123",
            )
        ),
    )
    monkeypatch.setattr(internal_evals.GoalService, "create_goal", AsyncMock(return_value=created_snapshot))
    monkeypatch.setattr(internal_evals.GoalService, "get_goal", AsyncMock(return_value=created_snapshot))
    monkeypatch.setattr(internal_evals.GoalService, "list_continuations", AsyncMock(return_value=[]))
    monkeypatch.setattr(internal_evals.ConversationService, "get_marker", AsyncMock(return_value=None))
    monkeypatch.setattr(internal_evals, "create_goal_start_follow_up_run", AsyncMock(return_value=run))
    monkeypatch.setattr(goal_start_follow_up, "ensure_goal_background_run_slot", AsyncMock())
    monkeypatch.setattr(goal_start_follow_up, "trigger_agent_follow_up", capture_follow_up)
    monkeypatch.setattr(
        goal_start_follow_up,
        "checkpoint_active_goal_after_completed_run_result",
        AsyncMock(return_value=GoalCheckpointRunResult("checkpointed", waiting_snapshot)),
    )
    monkeypatch.setattr(
        goal_start_follow_up,
        "enforce_goal_turn_contract",
        AsyncMock(return_value=waiting_snapshot),
    )
    monkeypatch.setattr(goal_start_follow_up, "finish_conversation_run_best_effort", AsyncMock())
    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_conversation_parts",
        AsyncMock(
            return_value=[
                ConversationPartData(
                    id=goal_start_follow_up_part_id(created_snapshot.goal.id),
                    conversation_id=created_snapshot.goal.conversation_id,
                    part_type="user",
                    seq=1,
                    content="hidden goal seed",
                    root_call_id=root_call_id,
                    extra_metadata={"ui_hidden": True},
                ),
                ConversationPartData(
                    id=RealTestDataFactory.create_unique_id("msg"),
                    conversation_id=created_snapshot.goal.conversation_id,
                    part_type="agent_text",
                    seq=2,
                    content="I prepared the next step and am waiting for review.",
                    root_call_id=root_call_id,
                    status="completed",
                ),
            ]
        ),
    )

    response = client.post(
        "/internal/evals/agent-123/goal-turn",
        headers={"X-AgentFlow-Eval-Fixture-Set": "core"},
        json={
            "trigger": "start",
            "goal": {
                "objective": created_snapshot.goal.objective,
                "criteria": [{"title": "The next step is ready for review."}],
            },
        },
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["conversation_id"] == created_snapshot.goal.conversation_id
    assert payload["conversation_run_id"] == run.id
    assert payload["goal"]["goal"]["status"] == "waiting"
    assert payload["transcript"][1]["content"] == "I prepared the next step and am waiting for review."

    request_context = captured_context["request_context"]
    assert request_context.eval_fixture_set == "core"
    assert request_context.goal_mode_active is True
    assert any(
        block.startswith(f"<{GOAL_MODE_PROMPT_BLOCK_NAME}>") for block in request_context.user_prompt_reminder_blocks
    )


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
        created_at=now,
        updated_at=now,
    )
    record = GoalContinuationRequestRecord(
        snapshot=snapshot,
        continuation_id=continuation.id,
        idempotency_key=RealTestDataFactory.create_unique_id("event"),
        event_type="continuation_requested",
        continuation_status="completed",
    )
    root_call_id = internal_evals.goal_continuation_follow_up_call_id(record)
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
    monkeypatch.setattr(internal_evals, "run_goal_continuation_follow_up", run_driver)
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

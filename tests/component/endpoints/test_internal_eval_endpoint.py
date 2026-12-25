from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import execution as execution_routes, internal_evals
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    MACHINE_CONVERSATIONS_SCOPE,
    MACHINE_EVAL_AGENTS_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
)
from agentflow_core.app.schemas.internal_evals import (
    EvalGoalContinuationTurnRequest,
)
from agentflow_core.goals.models import GoalContinuationData, GoalRunData, GoalSnapshot
from agentflow_core.goals.service_support import GoalContinuationRequestRecord
from agentflow_core.goals.wake_types import WakeReason
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.utils.real_data_factory import RealTestDataFactory


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(execution_routes.internal_router)
    return app


def _error_body(code: str, message: str) -> dict[str, object]:
    """The body production's ApiError handler renders: the code, the message and its deprecated detail mirror."""
    return {"code": code, "message": message, "request_id": "unknown", "details": None, "detail": message}


async def _machine_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="contoso-api-client@clients",
        kind="service",
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="service-user",
        tenant_name="contoso",
        name="contoso-api",
        auth0_client_id="contoso-api-client",
        token_scopes=[MACHINE_CONVERSATIONS_SCOPE, MACHINE_EVAL_CHAT_SCOPE, MACHINE_EVAL_AGENTS_SCOPE],
    )


async def _user_principal() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_123"),
        email="user@example.com",
        tenant_name="contoso",
        name="Example User",
        principal_type="user",
    )


def test_internal_eval_chat_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)

    chat_mock = AsyncMock(return_value={"events": [{"type": "end"}]})
    monkeypatch.setattr(internal_evals, "execute_agent_chat", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        json={
            "message": "Run this eval turn",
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
    assert kwargs["current_user"].principal_kind == "service"
    assert kwargs["evaluation"].environment is None
    assert UUID(kwargs["evaluation"].experiment_id).version == 4


def test_internal_eval_chat_accepts_registered_environment_header(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "execute_agent_chat", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        headers={"X-AgentFlow-Eval-Environment": "generic"},
        json={"message": "environment turn", "message_id": "msg-environment-generic", "stream": False},
    )

    assert response.status_code == 200
    assert chat_mock.await_args.kwargs["evaluation"].environment == "generic"
    bound = chat_mock.await_args.kwargs["current_user"]
    assert bound.identity.provider == "agentflow-eval"
    assert bound.credential_identity.subject == "contoso-api-client@clients"
    assert bound.credential_identity.kind == "service" and bound.tenant_name == "contoso"
    assert MACHINE_EVAL_CHAT_SCOPE in bound.token_scopes


def test_internal_eval_chat_accepts_validated_environment_header(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "execute_agent_chat", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        headers={"X-AgentFlow-Eval-Environment": "demo"},
        json={"message": "environment turn", "message_id": "msg-environment", "stream": False},
    )

    assert response.status_code == 200
    assert chat_mock.await_args.kwargs["evaluation"].environment == "demo"


def test_internal_eval_chat_rejects_unknown_environment_header(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "execute_agent_chat", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        headers={"X-AgentFlow-Eval-Environment": "unknown"},
        json={"message": "environment turn", "message_id": "msg-environment-bad", "stream": False},
    )

    assert response.status_code == 422
    chat_mock.assert_not_awaited()


async def _agent_chat_machine_principal() -> AuthenticatedPrincipal:
    # The native chat route admits machine tokens only with the agent-chat scope (its route policy).
    principal = await _machine_principal()
    return principal.model_copy(update={"token_scopes": (*principal.token_scopes, MACHINE_AGENT_CHAT_SCOPE)})


@pytest.mark.parametrize("principal_factory", [_user_principal, _agent_chat_machine_principal])
def test_environment_header_is_ignored_outside_internal_eval_route(monkeypatch, principal_factory):
    app = FastAPI()
    app.include_router(execution_routes.router)
    native_principals = []

    async def principal():
        resolved = await principal_factory()
        native_principals.append(resolved)
        return resolved

    app.dependency_overrides[execution_routes.get_current_principal] = principal
    client = TestClient(app)
    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr("agentflow_core.app.agent_chat_execution.execute_agent_chat", chat_mock)

    response = client.post(
        "/agents/agent-123/chat",
        headers={"X-AgentFlow-Eval-Environment": "demo"},
        json={"message": "normal turn", "message_id": "msg-normal", "stream": False},
    )

    assert response.status_code == 200
    assert "evaluation" not in chat_mock.await_args.kwargs
    assert chat_mock.await_args.kwargs["current_user"].identity == native_principals[0].identity


def test_internal_eval_chat_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _user_principal
    client = TestClient(app)

    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(internal_evals, "execute_agent_chat", chat_mock)

    response = client.post(
        "/internal/evals/agent-123/chat",
        json={
            "message": "Run this eval turn",
            "message_id": "msg-123",
            "stream": False,
            "verbose": True,
        },
    )

    assert response.status_code == 403
    assert response.json()["code"] == "permission_denied"
    assert response.json()["message"] == "Internal eval chat endpoint requires a machine principal."
    chat_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("principal_factory", "headers", "expected_status"),
    [
        (_user_principal, {"X-AgentFlow-Eval-Environment": "generic"}, 403),
        (_machine_principal, {}, 400),
    ],
)
def test_internal_eval_goal_turn_requires_machine_eval_context(
    monkeypatch,
    principal_factory,
    headers,
    expected_status,
) -> None:
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = principal_factory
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
            "goal": {"objective": "Prepare the next useful step for the Acme renewal."},
        },
        {
            "trigger": "continuation",
            "continuation": {
                "actor_id": "caller-selected-workflow-instance",
                "idempotency_key": "wake-123",
            },
        },
    ],
)
def test_internal_eval_goal_turn_rejects_invalid_payload(monkeypatch, payload: dict[str, object]) -> None:
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)
    get_conversation = AsyncMock()
    monkeypatch.setattr(internal_evals.ConversationService, "get_conversation", get_conversation)

    response = client.post(
        "/internal/evals/agent-123/goal-turn",
        headers={"X-AgentFlow-Eval-Environment": "generic"},
        json=payload,
    )

    assert response.status_code == 422
    get_conversation.assert_not_awaited()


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
        agent_id="agent-123",
        current_principal=principal,
        eval_environment="generic",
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
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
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
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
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
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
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
    app.dependency_overrides[execution_routes.get_current_principal] = _user_principal
    client = TestClient(app)

    monkeypatch.setattr(internal_evals, "get_agent_registry", lambda: _FakeRegistry())

    response = client.get("/internal/evals/agents")

    assert response.status_code == 403
    assert response.json() == _error_body(
        "machine_principal_required", "Internal eval agents endpoint requires a machine principal."
    )


def test_internal_eval_models_allows_machine_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)

    from agentflow_core.app.endpoints.meta import catalog_model_payloads

    published = next(row for row in catalog_model_payloads() if row["id"] == "openai/gpt-5.4")
    tenant_payloads = AsyncMock(return_value=[published])
    monkeypatch.setattr(internal_evals, "tenant_model_payloads", tenant_payloads)

    response = client.get("/internal/evals/models")

    assert response.status_code == 200
    assert response.json() == {"models": [published]}
    tenant_payloads.assert_awaited_once()


def test_internal_eval_models_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _user_principal
    client = TestClient(app)

    monkeypatch.setattr(
        internal_evals,
        "tenant_model_payloads",
        AsyncMock(return_value=[{"id": "openai/gpt-5.4", "name": "GPT-5.4", "provider": "openai"}]),
    )

    response = client.get("/internal/evals/models")

    assert response.status_code == 403
    assert response.json() == _error_body(
        "machine_principal_required", "Internal eval models endpoint requires a machine principal."
    )


def test_internal_eval_run_context_returns_guardrails(monkeypatch):
    from datetime import UTC, datetime

    from agentflow_core.database.base import ConversationRunData

    app = _build_test_app()
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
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
    app.dependency_overrides[execution_routes.get_current_principal] = _machine_principal
    client = TestClient(app)

    monkeypatch.setattr(
        internal_evals.ConversationService,
        "get_run",
        AsyncMock(return_value=None),
    )

    response = client.get("/internal/evals/runs/run_missing")

    assert response.status_code == 404

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import execution, internal_evals
from app.endpoints.principal_guards import MACHINE_EVAL_AGENTS_SCOPE, MACHINE_EVAL_CHAT_SCOPE
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.identity.principal import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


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

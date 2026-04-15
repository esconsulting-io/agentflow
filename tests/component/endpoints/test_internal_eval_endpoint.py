from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.endpoints import execution
from framework.middleware.auth0_middleware import Auth0User


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(execution.internal_router)
    return app


async def _machine_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="service-user",
        email="service-user",
        tenant_name="syncly",
        name="syncly-api",
        principal_type="machine",
        auth0_client_id="syncly-api-client",
        token_subject="syncly-api-client@clients",
    )


async def _user_principal() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|user_123",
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
    monkeypatch.setattr(execution, "chat_with_agent", chat_mock)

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


def test_internal_eval_chat_rejects_user_principal(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[execution.get_current_principal] = _user_principal
    client = TestClient(app)

    chat_mock = AsyncMock(return_value={"events": []})
    monkeypatch.setattr(execution, "chat_with_agent", chat_mock)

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

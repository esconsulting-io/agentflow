"""HTTP regression coverage for the tool-generation authoring contract."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import management
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.component, pytest.mark.regression]


def _current_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("tool-author"),
        email="tool-author@example.com",
        tenant_name="tenant-a",
        name="Tool Author",
    )


def _admin_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("tool-admin"),
        email="tool-admin@example.com",
        tenant_name="tenant-a",
        name="Tool Admin",
        token_scopes=("agentflow:admin",),
    )


def _machine_without_tool_scope() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|tool-author", kind="service"),
        principal_type="machine",
        email="tool-author-machine@example.com",
        tenant_name="tenant-a",
        name="Tool Author Machine",
        token_scopes=("agentflow:admin",),
    )


def _app(current_user: AuthenticatedPrincipal | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(management.router)
    app.dependency_overrides[management.get_current_user] = lambda: current_user or _current_user()
    return app


def test_tool_generation_requires_admin_and_excludes_approval_from_authoring_contract() -> None:
    client = TestClient(_app())
    llm_service = SimpleNamespace(
        create_chat_completion=AsyncMock(
            return_value=SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content="def lookup(query: str) -> str:\n    return query",
                        )
                    )
                ]
            )
        )
    )

    with patch.object(management.ServiceRegistry, "get", return_value=llm_service):
        blocked = client.post(
            "/agent/MainAgent/tools/generate",
            json={"specification": "Build a lookup tool", "name": "lookup"},
        )
    assert blocked.status_code == 403
    llm_service.create_chat_completion.assert_not_awaited()

    machine_client = TestClient(_app(_machine_without_tool_scope()))
    with patch.object(management.ServiceRegistry, "get", return_value=llm_service):
        missing_scope = machine_client.post(
            "/agent/MainAgent/tools/generate",
            json={"specification": "Build a lookup tool", "name": "lookup"},
        )
    assert missing_scope.status_code == 403
    llm_service.create_chat_completion.assert_not_awaited()

    admin_client = TestClient(_app(_admin_user()))
    with patch.object(management.ServiceRegistry, "get", return_value=llm_service):
        rejected = admin_client.post(
            "/agent/MainAgent/tools/generate",
            json={"specification": "Build a lookup tool", "require_approval": True},
        )
        accepted = admin_client.post(
            "/agent/MainAgent/tools/generate",
            json={"specification": "Build a lookup tool", "name": "lookup"},
        )

    assert rejected.status_code == 422
    assert "require_approval" in rejected.text
    assert accepted.status_code == 200
    response_payload = accepted.json()
    assert "require_approval" not in response_payload
    assert response_payload["function_code"] == "def lookup(query: str) -> str:\n    return query"
    assert response_payload["name"] == "lookup"
    assert response_payload["args_schema"]["type"] == "object"
    assert response_payload["args_schema"]["properties"]["query"] == {"type": "string"}
    assert response_payload["args_schema"]["required"] == ["query"]
    llm_service.create_chat_completion.assert_awaited_once()

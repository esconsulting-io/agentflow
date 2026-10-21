"""Execution entry points keep the unready-catalog contract.

Chat, direct tool runs and direct sub-agent runs wrap unexpected failures in a
generic 500. A catalog that is not ready for this application revision is not
one of those: every other gated route answers the structured retryable 503 with
``Retry-After``, and SDK retry contracts key on it.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
import pytest

from app import asgi
from app.asgi import app
from app.endpoints import direct_runs as direct_runs_module, execution as execution_module
from app.endpoints.principal_guards import MACHINE_EVAL_CHAT_SCOPE
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from framework.bootstrap.catalog_readiness import TenantCatalogNotReady
from framework.identity.principal import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_AGENT_ID = "agent-db-id"
_ROUTES = {
    "chat_stream": (f"/api/v1/agent/{_AGENT_ID}/chat", {"message": "hi", "message_id": "msg-1", "stream": True}),
    "chat_non_stream": (f"/api/v1/agent/{_AGENT_ID}/chat", {"message": "hi", "message_id": "msg-2", "stream": False}),
    "internal_eval_chat": (f"/internal/evals/{_AGENT_ID}/chat", {"message": "hi", "message_id": "msg-3"}),
    "prewarm": (f"/api/v1/agent/{_AGENT_ID}/prewarm", None),
    "tool_run": (f"/api/v1/agent/{_AGENT_ID}/tools/some_tool/run", {"arguments": {}}),
    "sub_agent_run": (f"/api/v1/agent/{_AGENT_ID}/subagents/sub-1/run", {"message": "hi", "message_id": "msg-4"}),
}


@pytest.fixture
def execution_client(monkeypatch: pytest.MonkeyPatch):
    """The real app with the agent load failing the way the registry fails it."""
    monkeypatch.setenv("AGENTFLOW_STRUCTURED_ERRORS", "true")
    asgi._structured_errors_enabled.cache_clear()
    state: dict[str, Any] = {"error": TenantCatalogNotReady, "lock_lease": SimpleNamespace(release=AsyncMock())}

    async def load_agent(_agent_id: str):
        raise state["error"]()

    async def acquire_lock_and_slot(*, current_user: Any, **_kwargs: Any):
        lifecycle = execution_module._ExecutionLifecycle(tenant_name=current_user.tenant_name)
        lifecycle.lock_lease = state["lock_lease"]
        return lifecycle

    monkeypatch.setattr(execution_module, "get_agent_by_id", load_agent)
    monkeypatch.setattr(direct_runs_module, "get_agent_by_id", load_agent)
    monkeypatch.setattr(execution_module, "_load_user_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(execution_module, "_resolve_request_tool_context_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(direct_runs_module, "_set_request_tool_context", AsyncMock())
    monkeypatch.setattr(execution_module, "_acquire_request_lock_and_slot", acquire_lock_and_slot)

    def principal_for(machine: bool):
        if machine:
            identity = PrincipalRef(
                provider="auth0", issuer="https://tenant.auth0.test", subject="eval-client@clients", kind="service"
            )
            return authenticated_principal_fixture(
                identity=identity,
                credential_identity=identity,
                email="service-user",
                tenant_name="test-tenant",
                auth0_client_id="eval-client",
                token_scopes=[MACHINE_EVAL_CHAT_SCOPE],
            )
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|catalog-readiness"),
            email="readiness@example.com",
            tenant_name="test-tenant",
        )

    def post(route: str):
        path, body = _ROUTES[route]
        principal = principal_for(machine=route == "internal_eval_chat")
        app.dependency_overrides[get_current_principal] = lambda: principal
        app.dependency_overrides[get_current_user] = lambda: principal
        return TestClient(app, raise_server_exceptions=False).post(
            path, json=body, headers={"X-Request-ID": "req-catalog-ready"}
        )

    previous = {dep: app.dependency_overrides.get(dep) for dep in (get_current_principal, get_current_user)}
    try:
        yield post, state
    finally:
        for dep, override in previous.items():
            if override is None:
                app.dependency_overrides.pop(dep, None)
            else:
                app.dependency_overrides[dep] = override
        asgi._structured_errors_enabled.cache_clear()


@pytest.mark.parametrize("route", list(_ROUTES))
def test_execution_routes_answer_the_retryable_503_for_an_unready_catalog(execution_client, route: str) -> None:
    post, state = execution_client

    response = post(route)

    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == "5"
    body = response.json()
    assert body["code"] == "tenant_catalog_not_ready"
    assert body["retryable"] is True
    assert body["retry_after_seconds"] == 5
    assert body["request_id"] == "req-catalog-ready"
    if route.startswith("chat") or route == "internal_eval_chat":
        # The dedup lock taken before the agent load is returned, so the
        # client's retry is not answered with a duplicate-submit conflict.
        state["lock_lease"].release.assert_awaited_once()


@pytest.mark.parametrize("route", ["chat_non_stream", "tool_run", "sub_agent_run"])
def test_other_unexpected_failures_still_answer_the_generic_500(execution_client, route: str) -> None:
    post, state = execution_client
    state["error"] = lambda: RuntimeError("boom")

    response = post(route)

    assert response.status_code == 500
    assert response.json()["detail"] == "Internal error"
    assert "Retry-After" not in response.headers

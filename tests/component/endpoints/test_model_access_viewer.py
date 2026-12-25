"""Saved-policy browsing never admits service, delegated, or runtime credentials."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import llm
from agentflow_core.app.middleware.auth import dependencies as auth_dependencies
from agentflow_core.identity.principal import AuthenticatedPrincipal, DelegatedActor
from agentflow_core.utils.principal_ref import PrincipalRef


def viewer_principal(**changes) -> AuthenticatedPrincipal:
    human = PrincipalRef(provider="entra", issuer="https://identity.example.test", subject="viewer", kind="human")
    return AuthenticatedPrincipal(
        **{
            "identity": human,
            "tenant_name": "viewer-test",
            "token_scopes": ("agentflow:conversations", "agentflow:agent:chat"),
            **changes,
        }
    )


def _error_body(code: str, message: str) -> dict[str, object]:
    """The body production's ApiError handler renders: the code, the message and its deprecated detail mirror."""
    return {"code": code, "message": message, "request_id": "unknown", "details": None, "detail": message}


@pytest.fixture
def viewer_app(monkeypatch):
    service_factory = MagicMock(side_effect=AssertionError("Forbidden caller reached tenant data"))
    monkeypatch.setattr(llm, "get_tenant_llm_service", service_factory)
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(llm.router, prefix="/api/v1")
    return app, service_factory


def test_anonymous_cannot_browse_saved_model_access(viewer_app):
    app, factory = viewer_app
    response = TestClient(app).get("/api/v1/llm/model-access")
    assert response.status_code == 401
    factory.assert_not_called()


@pytest.mark.parametrize("path", ["/api/v1/llm/model-access", "/api/v1/llm/config/pdf-vision"])
def test_unscoped_local_load_actor_remains_forbidden_even_with_dev_bypass(
    dev_auth_bypass, viewer_app, monkeypatch, path
):
    app, factory = viewer_app
    monkeypatch.setenv("DEV_TENANT_NAME", "viewer-test")
    principal = asyncio.run(auth_dependencies._get_dev_user())
    assert principal.token_scopes == ()
    app.dependency_overrides[llm.get_current_principal] = lambda: principal
    response = TestClient(app).get(path)
    assert response.status_code == 403
    assert response.json() == _error_body(
        "model_access_denied", "This endpoint requires a non-delegated user with model access permission."
    )
    factory.assert_not_called()


def test_unavailable_saved_policy_is_a_generic_service_error(viewer_app):
    app, factory = viewer_app
    service = MagicMock()
    service.get_model_access_settings = AsyncMock(side_effect=ConnectionError("PRIVATE_CONNECTION_CANARY"))
    factory.side_effect = None
    factory.return_value = service
    app.dependency_overrides[llm.get_current_principal] = lambda: viewer_principal()
    response = TestClient(app).get("/api/v1/llm/model-access")
    assert response.status_code == 503
    assert response.json() == _error_body("model_settings_unavailable", "Saved model access settings are unavailable.")
    service.get_model_access_settings.assert_awaited_once_with("viewer-test")


@pytest.mark.parametrize("credential", ["no_scope", "machine", "system", "delegated", "runtime_session"])
def test_saved_model_access_rejects_ineligible_credentials_before_data(viewer_app, credential):
    app, factory = viewer_app
    principal = viewer_principal()
    if credential == "no_scope":
        principal = viewer_principal(token_scopes=("agentflow:conversations",))
    elif credential in {"machine", "system"}:
        principal = viewer_principal(
            identity=principal.identity.model_copy(update={"kind": "service" if credential == "machine" else "system"}),
            token_scopes=("agentflow:admin",),
        )
    elif credential == "delegated":
        principal = viewer_principal(
            delegated_actor=DelegatedActor(identity=principal.identity),
            credential_identity=principal.identity.model_copy(update={"kind": "service"}),
            token_scopes=("agentflow:admin",),
        )
    else:
        principal = viewer_principal(token_use="runtime_session", token_scopes=("agentflow:admin",))
    app.dependency_overrides[llm.get_current_principal] = lambda: principal
    response = TestClient(app).get("/api/v1/llm/model-access")
    assert response.status_code == 403
    assert response.json() == _error_body(
        "model_access_denied", "This endpoint requires a non-delegated user with model access permission."
    )
    factory.assert_not_called()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("get", "/config", None),
        ("get", "/config/model-options", None),
        ("put", "/config/mode", {"mode": "byo"}),
        ("put", "/config/availability", {"enabled_models": ["openai/gpt-5.4"], "disabled_providers": []}),
        ("delete", "/config/9cc6417e-bf0d-467d-a971-e2ef6bed07e8", None),
        ("post", "/config/test-key", {"provider": "openai", "api_key": "synthetic-test-key"}),
        ("post", "/config/model-options/discover", {"provider": "bedrock", "api_key": "synthetic-test-key"}),
        ("post", "/config", {"provider": "openai", "api_key": "synthetic-test-key"}),
    ],
)
def test_viewer_policy_read_does_not_unlock_privileged_llm_routes(viewer_app, method, path, body):
    app, factory = viewer_app
    app.dependency_overrides[llm.get_current_principal] = lambda: viewer_principal()
    response = TestClient(app).request(method, "/api/v1/llm" + path, **({"json": body} if body else {}))
    assert response.status_code == 403
    factory.assert_not_called()

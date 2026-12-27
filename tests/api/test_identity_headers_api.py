"""Identity request headers across the real ASGI app: names, aliases, conflicts, and CORS."""

from __future__ import annotations

from unittest.mock import Mock

from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import dependencies as auth_dependencies

pytestmark = [pytest.mark.api]

_DEV_TENANT = "identity_header_dev_tenant"
_HEADER_TENANT = "identity_header_selected_tenant"


@pytest.fixture(autouse=True)
def _dev_bypass(dev_auth_bypass, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth_dependencies, "local_development_features_enabled", lambda: True)
    monkeypatch.setenv("DEV_TENANT_NAME", _DEV_TENANT)


@pytest.fixture
def bound_tenant(monkeypatch):
    bind = Mock(wraps=auth_dependencies._apply_tenant_context)
    monkeypatch.setattr(auth_dependencies, "_apply_tenant_context", bind)
    return bind


async def _features(headers: dict[str, str]):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/api/v1/features", headers=headers)


async def test_without_tenant_header_binds_dev_tenant(bound_tenant):
    response = await _features({})

    assert response.status_code == 200, response.text
    assert bound_tenant.call_args.args[0] == _DEV_TENANT


@pytest.mark.parametrize(
    "headers",
    [
        {"x-agentflow-tenant": _HEADER_TENANT},
        {"snc-tenant": _HEADER_TENANT},
        {"x-agentflow-tenant": _HEADER_TENANT, "snc-tenant": _HEADER_TENANT},
    ],
    ids=["agentflow-name", "snc-name", "both-names-same-value"],
)
async def test_tenant_header_selects_tenant_under_either_name(bound_tenant, headers: dict[str, str]):
    response = await _features(headers)

    assert response.status_code == 200, response.text
    assert bound_tenant.call_args.args[0] == _HEADER_TENANT


@pytest.mark.parametrize(
    ("headers", "detail"),
    [
        (
            {"x-agentflow-tenant": _HEADER_TENANT, "snc-tenant": _DEV_TENANT},
            "Conflicting x-agentflow-tenant and snc-tenant headers: send one value under x-agentflow-tenant.",
        ),
        (
            {"x-agentflow-user-id": "auth0|header-user", "snc-userid": "auth0|other-user"},
            "Conflicting x-agentflow-user-id and snc-userid headers: send one value under x-agentflow-user-id.",
        ),
    ],
    ids=["tenant", "user-id"],
)
async def test_conflicting_header_names_are_rejected(headers: dict[str, str], detail: str):
    response = await _features(headers)

    assert response.status_code == 400
    assert response.json()["detail"] == detail


@pytest.mark.parametrize(
    "headers",
    [
        {"x-agentflow-user-id": "auth0|header-user"},
        {"snc-userid": "auth0|header-user"},
        {"x-agentflow-user-id": "auth0|header-user", "snc-userid": "auth0|header-user"},
    ],
    ids=["agentflow-name", "snc-name", "both-names-same-value"],
)
async def test_user_id_header_is_accepted_under_either_name(bound_tenant, headers: dict[str, str]):
    response = await _features(headers)

    assert response.status_code == 200, response.text


@pytest.mark.parametrize("header_name", ["x-agentflow-user-id", "snc-userid"])
async def test_user_id_header_value_is_validated_under_the_name_it_was_sent(header_name: str):
    response = await _features({header_name: " auth0|header-user "})

    assert response.status_code == 403
    assert response.json()["detail"] == f"{header_name} header must be a non-empty string without padding."


async def test_cors_preflight_allows_identity_headers():
    requested = "authorization, x-agentflow-tenant, x-agentflow-user-id"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.options(
            "/api/v1/features",
            headers={
                "Origin": "http://localhost:8080",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": requested,
            },
        )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:8080"
    allowed = {value.strip() for value in response.headers["access-control-allow-headers"].split(",")}
    assert {"x-agentflow-tenant", "x-agentflow-user-id"} <= allowed

from unittest.mock import AsyncMock

import pytest
from starlette.datastructures import Headers

from app.endpoints import vapi_webhook
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.exceptions import ToolError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tools.calls.call_state import VapiCallState

pytestmark = pytest.mark.unit


def _principal(
    *,
    user_id: str = canonical_test_user_id("auth0|caller"),
    principal_type: str = "user",
    scopes: list[str] | None = None,
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="caller@example.com",
        tenant_name="syncly",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
    )


def test_vapi_missing_secret_bypass_defaults_unset_environment_to_dev(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)

    assert vapi_webhook._can_skip_vapi_secret() is True

    monkeypatch.setenv("ENVIRONMENT", "dev")

    assert vapi_webhook._can_skip_vapi_secret() is True

    monkeypatch.setenv("ENVIRONMENT", "production")

    assert vapi_webhook._can_skip_vapi_secret() is False


def test_vapi_missing_secret_accepts_unset_environment_webhooks(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("VAPI_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(vapi_webhook, "_VAPI_SECRET_LOGGED", False)

    class RequestStub:
        headers = Headers()

    assert vapi_webhook._verify_vapi_secret(RequestStub()) is True


async def test_vapi_machine_principal_is_not_tenant_admin_for_call_lookup():
    assert await vapi_webhook._is_tenant_admin(_principal(principal_type="machine")) is False


async def test_vapi_machine_principal_can_only_read_delegated_user_calls():
    state = VapiCallState(
        vapi_call_id="call_123",
        status="in-progress",
        phone_number="+15551234567",
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|owner"),
        contact_name=None,
        objective="Follow up",
    )

    assert await vapi_webhook._caller_can_access_call(
        state, _principal(user_id=canonical_test_user_id("auth0|owner"), principal_type="machine")
    )
    assert not await vapi_webhook._caller_can_access_call(
        state,
        _principal(user_id=canonical_test_user_id("auth0|other"), principal_type="machine"),
    )


async def test_lookup_call_by_phone_scopes_non_admin_to_current_user(monkeypatch):
    find_active_by_phone = AsyncMock(return_value=None)
    monkeypatch.setattr(vapi_webhook, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(vapi_webhook, "find_active_by_phone", find_active_by_phone)

    await vapi_webhook.lookup_call_by_phone(
        "+15551234567",
        current_user=_principal(user_id=canonical_test_user_id("auth0|caller")),
    )

    find_active_by_phone.assert_awaited_once_with(
        "+15551234567",
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|caller"),
    )


async def test_lookup_call_by_phone_allows_tenant_admin_scope(monkeypatch):
    find_active_by_phone = AsyncMock(return_value=None)
    monkeypatch.setattr(vapi_webhook, "_is_tenant_admin", AsyncMock(return_value=True))
    monkeypatch.setattr(vapi_webhook, "find_active_by_phone", find_active_by_phone)

    await vapi_webhook.lookup_call_by_phone(
        "+15551234567",
        current_user=_principal(user_id=canonical_test_user_id("auth0|admin")),
    )

    find_active_by_phone.assert_awaited_once_with(
        "+15551234567",
        tenant_id="syncly",
        user_id=None,
    )


async def test_lookup_call_by_phone_returns_400_for_invalid_phone(monkeypatch):
    find_active_by_phone = AsyncMock(
        side_effect=ToolError("phone_number must be E.164", tool_name="lookup_call_by_phone")
    )
    monkeypatch.setattr(vapi_webhook, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(vapi_webhook, "find_active_by_phone", find_active_by_phone)

    response = await vapi_webhook.lookup_call_by_phone(
        "not-a-phone",
        current_user=_principal(user_id=canonical_test_user_id("auth0|caller")),
    )

    assert response.status_code == 400


async def test_lookup_call_by_phone_returns_404_when_no_match(monkeypatch):
    find_active_by_phone = AsyncMock(return_value=None)
    monkeypatch.setattr(vapi_webhook, "_is_tenant_admin", AsyncMock(return_value=False))
    monkeypatch.setattr(vapi_webhook, "find_active_by_phone", find_active_by_phone)

    response = await vapi_webhook.lookup_call_by_phone(
        "+15551234567",
        current_user=_principal(user_id=canonical_test_user_id("auth0|caller")),
    )

    assert response.status_code == 404

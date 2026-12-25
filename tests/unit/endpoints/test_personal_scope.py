from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import personal_scope
from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.utils.principal_ref import PrincipalRef


def _principal(*, token_use: str | None = None, scope_path: tuple[dict, ...] = ()) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider="auth0",
            issuer="https://issuer.example",
            subject="user-1",
            kind="human",
        ),
        tenant_name="tenant-a",
        token_use=token_use,
        runtime_provider="fabrikam" if scope_path else None,
        runtime_scope_path=scope_path,
        account_id="downtown",
    )


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": []})


async def test_verified_admin_selection_uses_the_same_canonical_partition_as_runtime_sessions(monkeypatch):
    path = (
        {"provider": "fabrikam", "scopeType": "product", "scopeId": "product-a"},
        {"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown"},
    )
    resolved = _principal(scope_path=path)
    monkeypatch.setattr(personal_scope, "get_scoped_personal_principal", AsyncMock(return_value=resolved))
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)

    context = await personal_scope.get_personal_resource_context(_request(), _principal())

    assert context.principal is resolved
    assert context.scope_partition_key == canonical_scope_partition("tenant-a", list(path))


async def test_admin_selection_stays_on_legacy_partition_while_activation_is_off(monkeypatch):
    current = _principal()
    resolved = _principal(scope_path=({"provider": "fabrikam", "scopeType": "account", "scopeId": "downtown"},))
    resolve_principal = AsyncMock(return_value=resolved)
    monkeypatch.setattr(personal_scope, "get_scoped_personal_principal", resolve_principal)
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)

    context = await personal_scope.get_personal_resource_context(_request(), current)

    assert context.principal is current
    assert context.scope_partition_key is None
    resolve_principal.assert_not_awaited()


async def test_activation_rejects_non_runtime_requests_without_a_verified_scope(monkeypatch):
    current = _principal()
    resolve_principal = AsyncMock(return_value=current)
    monkeypatch.setattr(personal_scope, "get_scoped_personal_principal", resolve_principal)
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)

    with pytest.raises(ApiError) as exc:
        await personal_scope.get_personal_resource_context(_request(), current)

    assert exc.value.status_code == 403
    assert exc.value.code == "personal_scope_required"
    assert exc.value.message == "A verified selected scope is required for personal Wiki and Memory."
    resolve_principal.assert_awaited_once()


@pytest.mark.parametrize("activation_enabled", [True, False], ids=["activated", "operator-rollback"])
async def test_existing_runtime_session_keeps_its_frozen_partition(monkeypatch, activation_enabled):
    partition = "scope:v1:sha256:" + "a" * 64
    resolved = _principal(token_use="runtime_session").model_copy(
        update={"token_claims": {"scope_partition": partition, "scope_partition_enforced": True}}
    )
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", activation_enabled)
    set_auth_principal(resolved)
    try:
        context = await personal_scope.get_personal_resource_context(_request(), resolved)
    finally:
        clear_context()

    assert context.principal is resolved
    assert context.scope_partition_key == partition

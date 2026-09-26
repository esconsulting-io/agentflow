from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.endpoints import personal_scope
from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition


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
        runtime_scope_path=scope_path,
        account_id="downtown",
    )


def _request() -> Request:
    return Request({"type": "http", "method": "GET", "path": "/", "headers": []})


async def test_verified_admin_selection_uses_the_same_canonical_partition_as_runtime_sessions(monkeypatch):
    path = (
        {"provider": "xplor", "scopeType": "product", "scopeId": "product-a"},
        {"provider": "xplor", "scopeType": "account", "scopeId": "downtown"},
    )
    resolved = _principal(scope_path=path)
    monkeypatch.setattr(personal_scope, "get_scoped_personal_principal", AsyncMock(return_value=resolved))
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)

    context = await personal_scope.get_personal_resource_context(_request(), _principal())

    assert context.principal is resolved
    assert context.scope_partition_key == canonical_scope_partition("tenant-a", list(path))


async def test_admin_selection_stays_on_legacy_partition_while_activation_is_off(monkeypatch):
    current = _principal()
    resolved = _principal(scope_path=({"provider": "xplor", "scopeType": "account", "scopeId": "downtown"},))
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

    with pytest.raises(HTTPException) as exc:
        await personal_scope.get_personal_resource_context(_request(), current)

    assert exc.value.status_code == 403
    assert exc.value.detail == "A verified selected scope is required for personal Wiki and Memory."
    resolve_principal.assert_awaited_once()


async def test_existing_runtime_session_keeps_its_frozen_partition_after_operator_rollback(monkeypatch):
    resolved = _principal(token_use="runtime_session")
    partition = "scope:v1:sha256:" + "a" * 64
    monkeypatch.setattr(personal_scope, "get_scoped_personal_principal", AsyncMock(return_value=resolved))
    monkeypatch.setattr(personal_scope, "current_runtime_scope_partition", lambda: partition)
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)

    context = await personal_scope.get_personal_resource_context(_request(), resolved)

    assert context.scope_partition_key == partition

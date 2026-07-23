"""Tests for the principal guards.

Auth-service user-exchange admin tokens authorize from signed scopes. Legacy
user principals still flow through Syncly Core API's ``permissionType`` field;
the tests below mock ``framework.services.syncly_user_service`` so they remain
hermetic.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import pytest

from app.endpoints import principal_guards
from app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    is_tenant_admin_principal,
    is_tenant_admin_user_principal,
    principal_has_scope,
    require_machine_principal,
    require_scoped_machine_principal,
    require_tenant_admin_principal,
    require_tenant_scope_or_admin_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.identity.principal import DelegatedActor, PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _principal(
    *,
    principal_type: str = "user",
    scopes: list[str] | None = None,
    auth0_user_id: str = "auth0|test",
    raw_token: str | None = "fake-jwt",
    token_use: str | None = None,
    tenant_name: str = "test-tenant",
    admin_tenant_name: str | None = None,
    delegated: bool = False,
) -> AuthenticatedPrincipal:
    kind = "service" if principal_type == "machine" else "human"
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=auth0_user_id,
        kind=kind,
    )
    credential_identity = identity
    delegated_actor = None
    if delegated:
        credential_identity = PrincipalRef(
            provider="agentflow-auth",
            issuer="https://auth.example.com",
            subject="agentflow_backend",
            kind="service",
        )
        delegated_actor = DelegatedActor(identity=identity)
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=credential_identity,
        delegated_actor=delegated_actor,
        email="test@example.com",
        tenant_name=tenant_name,
        token_scopes=scopes or [],
        token_use=token_use,
        raw_token=raw_token,
        admin_tenant_name=admin_tenant_name,
    )


def _system_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="agentflow",
        issuer="agentflow://system",
        subject="scheduler",
        kind="system",
    )
    return authenticated_principal_fixture(identity=identity, credential_identity=identity, tenant_name="test-tenant")


@pytest.fixture(autouse=True)
def _configure_syncly_admin_provider(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(principal_guards.config_settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "syncly")


# ---------------------------------------------------------------------------
# User principals — Syncly users-table lookup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_admin_user_via_core_api_permission_type():
    current_principal = _principal()
    assert current_principal.user_id != current_principal.identity.subject
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ) as mock_lookup:
        await require_tenant_admin_principal(current_principal, detail="Tenant admin required.")
    mock_lookup.assert_awaited_once_with(auth0_user_id="auth0|test", tenant_name="test-tenant")


@pytest.mark.asyncio
async def test_auth_service_user_exchange_admin_scope_accepted_without_core_lookup():
    mock_lookup = AsyncMock()
    with patch("app.endpoints.principal_guards.get_user_permission_type", new=mock_lookup):
        await require_tenant_admin_principal(
            _principal(scopes=["agentflow:admin"], token_use="user_exchange"),
            detail="Tenant admin required.",
        )
    mock_lookup.assert_not_called()


@pytest.mark.asyncio
async def test_direct_user_admin_scope_is_installation_authoritative():
    mock_lookup = AsyncMock(return_value="default")
    with patch("app.endpoints.principal_guards.get_user_permission_type", new=mock_lookup):
        await require_tenant_admin_principal(
            _principal(scopes=["agentflow:admin"]),
            detail="Tenant admin required.",
        )
    mock_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_plain_user_principal_without_token_use_honors_signed_scope():
    current_principal = SimpleNamespace(
        principal_type="user",
        user_id=canonical_test_user_id("auth0|plain"),
        tenant_name="test-tenant",
        token_scopes=["agentflow:admin"],
    )
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ) as mock_lookup:
        await require_tenant_admin_principal(current_principal, detail="Tenant admin required.")
    mock_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_standalone_direct_user_requires_signed_admin_scope(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(principal_guards.config_settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_admin_principal(_principal(scopes=[]), detail="Tenant admin required.")
    assert exc_info.value.status_code == 403

    await require_tenant_admin_principal(
        _principal(scopes=["agentflow:admin"]),
        detail="Tenant admin required.",
    )


@pytest.mark.asyncio
async def test_auth_service_user_exchange_without_admin_scope_falls_back_to_core_lookup():
    with (
        patch(
            "app.endpoints.principal_guards.get_user_permission_type",
            new=AsyncMock(return_value="default"),
        ) as mock_lookup,
        pytest.raises(HTTPException) as exc_info,
    ):
        await require_tenant_admin_principal(
            _principal(scopes=["agentflow:conversations"], token_use="user_exchange"),
            detail="Tenant admin required.",
        )
    assert exc_info.value.status_code == 403
    mock_lookup.assert_awaited_once_with(auth0_user_id="auth0|test", tenant_name="test-tenant")


@pytest.mark.asyncio
async def test_delegated_user_exchange_without_admin_scope_never_uses_core_lookup():
    mock_lookup = AsyncMock(return_value="admin")
    with (
        patch("app.endpoints.principal_guards.get_user_permission_type", new=mock_lookup),
        pytest.raises(HTTPException) as exc_info,
    ):
        await require_tenant_admin_principal(
            _principal(
                scopes=["agentflow:conversations"],
                token_use="user_exchange",
                delegated=True,
            ),
            detail="Tenant admin required.",
        )
    assert exc_info.value.status_code == 403
    mock_lookup.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_user_rejected():
    with (
        patch(
            "app.endpoints.principal_guards.get_user_permission_type",
            new=AsyncMock(return_value="default"),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await require_tenant_admin_principal(_principal(), detail="Tenant admin required.")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_lookup_failure_fails_closed():
    """Network / 5xx / malformed Core API response → not admin."""
    with (
        patch(
            "app.endpoints.principal_guards.get_user_permission_type",
            new=AsyncMock(return_value=None),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await require_tenant_admin_principal(_principal(), detail="Tenant admin required.")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_user_without_raw_token_uses_core_permission_lookup():
    """Tenant-admin lookup uses Syncly internal auth, not the caller JWT."""
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ) as mock_lookup:
        await require_tenant_admin_principal(
            _principal(raw_token=None),
            detail="Tenant admin required.",
        )
    mock_lookup.assert_awaited_once_with(auth0_user_id="auth0|test", tenant_name="test-tenant")


@pytest.mark.asyncio
async def test_scoped_user_uses_admin_tenant_for_core_permission_lookup():
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ) as mock_lookup:
        await require_tenant_admin_principal(
            _principal(
                admin_tenant_name="xplor",
                tenant_name="xplor_xas_sandbox_bms",
            ),
            detail="Tenant admin required.",
        )
    mock_lookup.assert_awaited_once_with(auth0_user_id="auth0|test", tenant_name="xplor")


@pytest.mark.asyncio
async def test_dev_bypass_user_treated_as_admin(monkeypatch):
    """``DEV_AUTH_BYPASS`` users get admin without a Core API call."""
    monkeypatch.setattr("app.endpoints.principal_guards.settings.DEV_AUTH_BYPASS", True)
    mock = AsyncMock()
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=mock,
    ):
        await require_tenant_admin_principal(
            _principal(auth0_user_id="dev|local-dev-user", raw_token=None),
            detail="Tenant admin required.",
        )
    mock.assert_not_called()


@pytest.mark.asyncio
async def test_dev_bypass_user_id_rejected_without_dev_auth_bypass(monkeypatch):
    """``dev|local-dev-user`` ID alone doesn't grant admin in production.

    Bugbot called this out as a prod escalation risk: an Auth0 user whose
    ``sub`` is coincidentally ``dev|local-dev-user`` (e.g. via a custom DB
    connection) would skip the Core API lookup and inherit tenant-admin.
    Gate the short-circuit on ``DEV_AUTH_BYPASS`` so it only fires in
    explicitly-flagged dev / test environments.
    """
    monkeypatch.setattr("app.endpoints.principal_guards.settings.DEV_AUTH_BYPASS", False)
    with (
        patch(
            "app.endpoints.principal_guards.get_user_permission_type",
            new=AsyncMock(return_value="default"),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await require_tenant_admin_principal(
            _principal(auth0_user_id="dev|local-dev-user", raw_token="real-jwt"),
            detail="Tenant admin required.",
        )
    assert exc_info.value.status_code == 403


# ---------------------------------------------------------------------------
# Machine principals — explicit ``agentflow:admin`` scope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_machine_with_admin_scope_accepted():
    await require_tenant_admin_principal(
        _principal(principal_type="machine", scopes=["agentflow:admin"], raw_token=None),
        detail="Tenant admin required.",
    )


@pytest.mark.asyncio
async def test_machine_without_admin_scope_rejected():
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_admin_principal(
            _principal(principal_type="machine", scopes=["agentflow:conversations"], raw_token=None),
            detail="Tenant admin required.",
        )
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_system_principal_is_never_tenant_admin():
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_admin_principal(_system_principal(), detail="Tenant admin required.")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_machine_with_namespace_wildcard_accepted():
    """``agentflow:*`` covers ``agentflow:admin`` via hierarchical match."""
    await require_tenant_admin_principal(
        _principal(principal_type="machine", scopes=["agentflow:*"], raw_token=None),
        detail="Tenant admin required.",
    )


# ---------------------------------------------------------------------------
# Narrow tenant-setting scopes with tenant-admin fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("principal_type", ["user", "machine"])
async def test_tenant_setting_guard_accepts_narrow_scoped_user_and_machine(principal_type: str):
    await require_tenant_scope_or_admin_principal(
        _principal(
            principal_type=principal_type,
            scopes=[BRANDING_WRITE_SCOPE],
            raw_token=None if principal_type == "machine" else "fake-jwt",
        ),
        required_scope=BRANDING_WRITE_SCOPE,
        detail="Branding permission required.",
    )


@pytest.mark.asyncio
async def test_tenant_setting_guard_preserves_legacy_admin_fallback():
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ) as mock_lookup:
        await require_tenant_scope_or_admin_principal(
            _principal(scopes=[]),
            required_scope=AGENT_IDENTITY_WRITE_SCOPE,
            detail="Agent identity permission required.",
        )

    mock_lookup.assert_awaited_once_with(auth0_user_id="auth0|test", tenant_name="test-tenant")


@pytest.mark.asyncio
async def test_tenant_setting_guard_preserves_signed_admin_scope_fallback():
    await require_tenant_scope_or_admin_principal(
        _principal(scopes=["agentflow:admin"]),
        required_scope=AGENT_IDENTITY_WRITE_SCOPE,
        detail="Agent identity permission required.",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["agentflow:branding:*", "agentflow:*"])
async def test_tenant_setting_guard_inherits_hierarchical_wildcards(scope: str):
    await require_tenant_scope_or_admin_principal(
        _principal(principal_type="machine", scopes=[scope], raw_token=None),
        required_scope=BRANDING_WRITE_SCOPE,
        detail="Branding permission required.",
    )


@pytest.mark.asyncio
async def test_tenant_setting_guard_rejects_ordinary_user():
    with (
        patch(
            "app.endpoints.principal_guards.get_user_permission_type",
            new=AsyncMock(return_value="default"),
        ),
        pytest.raises(HTTPException) as exc_info,
    ):
        await require_tenant_scope_or_admin_principal(
            _principal(scopes=["agentflow:conversations"]),
            required_scope=BRANDING_WRITE_SCOPE,
            detail="Branding permission required.",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Branding permission required."


@pytest.mark.asyncio
async def test_tenant_setting_guard_rejects_unknown_principal_even_with_wildcard():
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_scope_or_admin_principal(
            _system_principal().model_copy(update={"token_scopes": ("agentflow:*",)}),
            required_scope=BRANDING_WRITE_SCOPE,
            detail="Branding permission required.",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Branding permission required."


# ---------------------------------------------------------------------------
# is_tenant_admin_principal / is_tenant_admin_user_principal
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_is_tenant_admin_principal_accepts_admin_user():
    with patch(
        "app.endpoints.principal_guards.get_user_permission_type",
        new=AsyncMock(return_value="admin"),
    ):
        assert await is_tenant_admin_principal(_principal(), detail="Tenant admin required.")


@pytest.mark.asyncio
async def test_is_tenant_admin_principal_accepts_admin_machine():
    assert await is_tenant_admin_principal(
        _principal(principal_type="machine", scopes=["agentflow:admin"], raw_token=None),
        detail="Tenant admin required.",
    )


@pytest.mark.asyncio
async def test_is_tenant_admin_user_principal_rejects_machines():
    """Machine tokens, even with admin scope, aren't ``user`` principals."""
    assert not await is_tenant_admin_user_principal(
        _principal(principal_type="machine", scopes=["agentflow:admin"], raw_token=None),
        detail="Tenant admin required.",
    )


# ---------------------------------------------------------------------------
# Other guard utilities (unchanged behaviour, smoke-checked)
# ---------------------------------------------------------------------------


def test_require_scoped_machine_principal_rejects_user_principal():
    with pytest.raises(HTTPException) as exc_info:
        require_scoped_machine_principal(
            _principal(scopes=["agentflow:llm-key:resolve"]),
            required_scope="agentflow:llm-key:resolve",
            detail="Machine required.",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine required."


def test_require_scoped_machine_principal_allows_local_dev_bypass(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(principal_guards.settings, "DEV_AUTH_BYPASS", True)

    require_scoped_machine_principal(
        _principal(auth0_user_id="dev|local-dev-user", scopes=[]),
        required_scope="agentflow:goals:continuations:request",
        detail="Machine required.",
    )


def test_require_machine_principal_still_rejects_local_dev_bypass(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(principal_guards.settings, "DEV_AUTH_BYPASS", True)

    with pytest.raises(HTTPException) as exc_info:
        require_machine_principal(
            _principal(auth0_user_id="dev|local-dev-user", scopes=[]),
            detail="Machine required.",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine required."


def test_require_scoped_machine_principal_rejects_missing_scope():
    with pytest.raises(HTTPException) as exc_info:
        require_scoped_machine_principal(
            _principal(principal_type="machine", scopes=["agentflow:conversations"], raw_token=None),
            required_scope="agentflow:llm-key:resolve",
            detail="Machine required.",
        )

    assert exc_info.value.status_code == 403
    assert "agentflow:llm-key:resolve" in exc_info.value.detail


def test_require_scoped_machine_principal_accepts_exact_and_wildcard_scopes():
    require_scoped_machine_principal(
        _principal(principal_type="machine", scopes=["agentflow:llm-key:resolve"], raw_token=None),
        required_scope="agentflow:llm-key:resolve",
        detail="Machine required.",
    )
    require_scoped_machine_principal(
        _principal(principal_type="machine", scopes=["agentflow:*"], raw_token=None),
        required_scope="agentflow:llm-key:resolve",
        detail="Machine required.",
    )


def test_principal_has_scope_accepts_hierarchical_wildcards():
    principal = _principal(principal_type="machine", scopes=["agentflow:conversations:*"], raw_token=None)

    assert principal_has_scope(principal, "agentflow:conversations")
    assert principal_has_scope(principal, "agentflow:conversations:all")
    assert principal_has_scope(principal, "agentflow:conversations:debug")
    assert not principal_has_scope(principal, "agentflow:llm-key:resolve")

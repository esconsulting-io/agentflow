"""Tests for token-authoritative principal guards."""

from __future__ import annotations

from fastapi import HTTPException
import pytest

from app.endpoints import principal_guards
from app.endpoints.principal_guards import (
    AGENT_IDENTITY_WRITE_SCOPE,
    BRANDING_WRITE_SCOPE,
    is_dev_bypass_principal,
    is_tenant_admin_principal,
    is_tenant_admin_user_principal,
    principal_has_scope,
    require_machine_principal,
    require_scoped_machine_principal,
    require_tenant_admin_principal,
    require_tenant_scope_or_admin_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.identity.principal import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _principal(
    *,
    principal_type: str = "user",
    scopes: list[str] | None = None,
    auth0_user_id: str = "auth0|test",
    raw_token: str | None = "fake-jwt",
    tenant_name: str = "test-tenant",
) -> AuthenticatedPrincipal:
    kind = "service" if principal_type == "machine" else "human"
    identity = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=auth0_user_id,
        kind=kind,
    )
    return authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="test@example.com",
        tenant_name=tenant_name,
        token_scopes=scopes or [],
        raw_token=raw_token,
    )


def _system_principal() -> AuthenticatedPrincipal:
    identity = PrincipalRef(
        provider="agentflow",
        issuer="agentflow://system",
        subject="scheduler",
        kind="system",
    )
    return authenticated_principal_fixture(identity=identity, credential_identity=identity, tenant_name="test-tenant")


# ---------------------------------------------------------------------------
# User principals — signed permissions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_with_signed_admin_permission_is_accepted():
    await require_tenant_admin_principal(
        _principal(scopes=["agentflow:admin"]),
        detail="Tenant admin required.",
    )


@pytest.mark.asyncio
async def test_user_without_signed_admin_permission_is_rejected():
    with pytest.raises(HTTPException) as exc_info:
        await require_tenant_admin_principal(_principal(), detail="Tenant admin required.")
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_dev_bypass_user_treated_as_admin(monkeypatch):
    """``DEV_AUTH_BYPASS`` users get admin without a signed token."""
    monkeypatch.setattr("app.endpoints.principal_guards.settings.DEV_AUTH_BYPASS", True)
    await require_tenant_admin_principal(
        _principal(auth0_user_id="dev|local-dev-user", raw_token=None),
        detail="Tenant admin required.",
    )


@pytest.mark.asyncio
async def test_dev_bypass_user_id_rejected_without_dev_auth_bypass(monkeypatch):
    """``dev|local-dev-user`` ID alone doesn't grant admin in production.

    Bugbot called this out as a prod escalation risk: an Auth0 user whose
    ``sub`` is coincidentally ``dev|local-dev-user`` (e.g. via a custom DB
    connection) would otherwise inherit tenant-admin.
    Gate the short-circuit on ``DEV_AUTH_BYPASS`` so it only fires in
    explicitly-flagged dev / test environments.
    """
    monkeypatch.setattr("app.endpoints.principal_guards.settings.DEV_AUTH_BYPASS", False)
    with pytest.raises(HTTPException) as exc_info:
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
    with pytest.raises(HTTPException) as exc_info:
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
    assert await is_tenant_admin_principal(
        _principal(scopes=["agentflow:admin"]),
        detail="Tenant admin required.",
    )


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


def test_is_dev_bypass_principal_accepts_agentflow_dev_provider(monkeypatch):
    monkeypatch.setattr(principal_guards.settings, "DEV_AUTH_BYPASS", True)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("user-alex-001"),
        email="alex.morgan@example.com",
        tenant_name="contoso",
        name="Alex Morgan",
    )
    principal = principal.model_copy(
        update={
            "identity": PrincipalRef(
                provider="agentflow-dev",
                issuer="agentflow://local-development",
                subject="user-alex-001",
                kind="human",
            )
        }
    )

    assert is_dev_bypass_principal(principal)


def test_is_dev_bypass_principal_rejects_agentflow_dev_from_foreign_issuer(monkeypatch):
    monkeypatch.setattr(principal_guards.settings, "DEV_AUTH_BYPASS", True)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("user-alex-001"),
        email="alex.morgan@example.com",
        tenant_name="contoso",
        name="Alex Morgan",
        identity=PrincipalRef(
            provider="agentflow-dev",
            issuer="https://identity.example.test",
            subject="user-alex-001",
            kind="human",
        ),
    )

    assert is_dev_bypass_principal(principal) is False

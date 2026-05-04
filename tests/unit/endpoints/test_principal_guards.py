from fastapi import HTTPException
import pytest

from app.endpoints.principal_guards import (
    is_tenant_admin_principal,
    is_tenant_admin_user_principal,
    principal_has_scope,
    require_admin_principal,
    require_scoped_machine_principal,
    require_tenant_admin_principal,
)
from app.middleware.auth0_middleware import AUTH0_CLAIM_KEY, Auth0User, _extract_agentflow_role_scopes


def _principal(*, principal_type: str = "user", scopes: list[str] | None = None) -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes or [],
    )


def test_require_admin_principal_accepts_configured_admin_scope():
    require_admin_principal(_principal(scopes=["agentflow:admin"]))


def test_require_admin_principal_rejects_non_admin_user():
    with pytest.raises(HTTPException) as exc_info:
        require_admin_principal(_principal(scopes=["profile:read"]))

    assert exc_info.value.status_code == 403


def test_require_admin_principal_rejects_machine_principal():
    with pytest.raises(HTTPException) as exc_info:
        require_admin_principal(_principal(principal_type="machine", scopes=["agentflow:admin"]))

    assert exc_info.value.status_code == 403


def test_require_tenant_admin_principal_accepts_scoped_machine_principal():
    require_tenant_admin_principal(
        _principal(principal_type="machine", scopes=["agentflow:admin"]),
        detail="Tenant admin required.",
    )


def test_require_tenant_admin_principal_rejects_unscoped_machine_principal():
    with pytest.raises(HTTPException) as exc_info:
        require_tenant_admin_principal(
            _principal(principal_type="machine", scopes=["agentflow:conversations"]),
            detail="Tenant admin required.",
        )

    assert exc_info.value.status_code == 403


def test_require_tenant_admin_principal_accepts_machine_namespace_wildcard():
    require_tenant_admin_principal(
        _principal(principal_type="machine", scopes=["agentflow:*"]),
        detail="Tenant admin required.",
    )


def test_is_tenant_admin_principal_accepts_scoped_machine_principal():
    assert is_tenant_admin_principal(
        _principal(principal_type="machine", scopes=["agentflow:admin"]),
        detail="Tenant admin required.",
    )


def test_is_tenant_admin_user_principal_rejects_scoped_machine_principal():
    assert not is_tenant_admin_user_principal(
        _principal(principal_type="machine", scopes=["agentflow:admin"]),
        detail="Tenant admin required.",
    )


def test_require_scoped_machine_principal_rejects_user_principal():
    with pytest.raises(HTTPException) as exc_info:
        require_scoped_machine_principal(
            _principal(scopes=["agentflow:llm-key:resolve"]),
            required_scope="agentflow:llm-key:resolve",
            detail="Machine required.",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine required."


def test_require_scoped_machine_principal_rejects_missing_scope():
    with pytest.raises(HTTPException) as exc_info:
        require_scoped_machine_principal(
            _principal(principal_type="machine", scopes=["agentflow:conversations"]),
            required_scope="agentflow:llm-key:resolve",
            detail="Machine required.",
        )

    assert exc_info.value.status_code == 403
    assert "agentflow:llm-key:resolve" in exc_info.value.detail


def test_require_scoped_machine_principal_accepts_exact_and_wildcard_scopes():
    require_scoped_machine_principal(
        _principal(principal_type="machine", scopes=["agentflow:llm-key:resolve"]),
        required_scope="agentflow:llm-key:resolve",
        detail="Machine required.",
    )
    require_scoped_machine_principal(
        _principal(principal_type="machine", scopes=["agentflow:*"]),
        required_scope="agentflow:llm-key:resolve",
        detail="Machine required.",
    )


def test_principal_has_scope_accepts_hierarchical_wildcards():
    principal = _principal(principal_type="machine", scopes=["agentflow:conversations:*"])

    assert principal_has_scope(principal, "agentflow:conversations")
    assert principal_has_scope(principal, "agentflow:conversations:all")
    assert principal_has_scope(principal, "agentflow:conversations:debug")
    assert not principal_has_scope(principal, "agentflow:llm-key:resolve")


def test_agent_kb_admin_rejects_unscoped_machine_principal():
    from app.endpoints.knowledge_bases_catalog import _is_agent_kb_admin

    assert not _is_agent_kb_admin(_principal(principal_type="machine", scopes=["agentflow:conversations"]))


def test_agent_kb_admin_list_flag_rejects_scoped_machine_principal():
    from app.endpoints.knowledge_bases_catalog import _is_agent_kb_admin

    assert not _is_agent_kb_admin(_principal(principal_type="machine", scopes=["agentflow:admin"]))


def test_agent_kb_admin_list_flag_accepts_scoped_user_principal():
    from app.endpoints.knowledge_bases_catalog import _is_agent_kb_admin

    assert _is_agent_kb_admin(_principal(scopes=["agentflow:admin"]))


def test_extract_agentflow_role_scopes_accepts_custom_role_lists():
    assert _extract_agentflow_role_scopes({AUTH0_CLAIM_KEY: {"roles": ["member", "admin"]}}) == ["agentflow:admin"]

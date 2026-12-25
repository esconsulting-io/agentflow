from __future__ import annotations

import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.tool_permissions import require_tool_scope_for_machine
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture


def _principal(*, principal_type: str, scopes: list[str]) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id="auth0|test",
        email="test@example.com",
        tenant_name="test-tenant",
        principal_type=principal_type,  # type: ignore[arg-type]
        token_scopes=scopes,
    )


@pytest.mark.protected_behavior("security-0287")
def test_require_tool_scope_for_machine_allows_user_principals_without_tool_scopes() -> None:
    require_tool_scope_for_machine(_principal(principal_type="user", scopes=["openid", "profile"]), "tools:write")


@pytest.mark.protected_behavior("security-0291")
def test_require_tool_scope_for_machine_rejects_machine_principals_without_tool_scope() -> None:
    with pytest.raises(ApiError) as exc_info:
        require_tool_scope_for_machine(
            _principal(principal_type="machine", scopes=["agentflow:conversations"]),
            "tools:write",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Missing required tool scope: tools:write"


@pytest.mark.protected_behavior("security-0290")
def test_require_tool_scope_for_machine_rejects_machine_principals_without_scopes() -> None:
    with pytest.raises(ApiError) as exc_info:
        require_tool_scope_for_machine(_principal(principal_type="machine", scopes=[]), "tools:write")

    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Missing required tool scope: tools:write"


@pytest.mark.protected_behavior("security-0288")
def test_require_tool_scope_for_machine_rejects_agentflow_admin_without_tool_scope() -> None:
    with pytest.raises(ApiError) as exc_info:
        require_tool_scope_for_machine(_principal(principal_type="machine", scopes=["agentflow:admin"]), "tools:write")

    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Missing required tool scope: tools:write"


@pytest.mark.protected_behavior("security-0289")
def test_require_tool_scope_for_machine_rejects_bare_admin_scope() -> None:
    with pytest.raises(ApiError) as exc_info:
        require_tool_scope_for_machine(_principal(principal_type="machine", scopes=["admin"]), "tools:write")

    assert exc_info.value.status_code == 403
    assert exc_info.value.message == "Missing required tool scope: tools:write"


@pytest.mark.protected_behavior("security-0286")
@pytest.mark.parametrize("scope", ["tools:write", "tools:*", "tools:admin"])
def test_require_tool_scope_for_machine_allows_machine_principals_with_tool_scope(scope: str) -> None:
    require_tool_scope_for_machine(_principal(principal_type="machine", scopes=[scope]), "tools:write")

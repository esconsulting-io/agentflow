from fastapi import HTTPException
import pytest

from app.endpoints.principal_guards import (
    MACHINE_AGENT_CHAT_SCOPE,
    MACHINE_EVAL_CHAT_SCOPE,
    require_user_or_scoped_machine_principal_any,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _machine(scopes: list[str]) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("svc|eval-runner"),
        tenant_name="contoso",
        principal_type="machine",
        token_scopes=scopes,
    )


def test_user_or_machine_any_accepts_eval_chat_scope_without_agent_chat_scope():
    require_user_or_scoped_machine_principal_any(
        _machine([MACHINE_EVAL_CHAT_SCOPE]),
        required_scopes=(MACHINE_AGENT_CHAT_SCOPE, MACHINE_EVAL_CHAT_SCOPE),
        detail="forbidden",
    )


def test_user_or_machine_any_accepts_existing_agent_chat_scope():
    require_user_or_scoped_machine_principal_any(
        _machine([MACHINE_AGENT_CHAT_SCOPE]),
        required_scopes=(MACHINE_AGENT_CHAT_SCOPE, MACHINE_EVAL_CHAT_SCOPE),
        detail="forbidden",
    )


def test_user_or_machine_any_rejects_machine_missing_all_accepted_scopes():
    with pytest.raises(HTTPException) as exc_info:
        require_user_or_scoped_machine_principal_any(
            _machine(["agentflow:evals:agents"]),
            required_scopes=(MACHINE_AGENT_CHAT_SCOPE, MACHINE_EVAL_CHAT_SCOPE),
            detail="forbidden",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "forbidden"

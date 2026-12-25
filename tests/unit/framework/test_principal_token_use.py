"""token_use is a closed vocabulary read through the principal's predicates (CQ-064, rulebook SEC-5)."""

import pytest

from agentflow_core.identity.principal import AuthenticatedPrincipal, parse_token_use
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.parametrize("value", ["access", "password", "RUNTIME_SESSION", "", None, 1])
def test_unrecognized_token_use_grants_nothing(value):
    assert parse_token_use(value) is None


def test_stored_snapshot_with_a_retired_token_use_still_loads():
    payload = authenticated_principal_fixture(user_id="u", tenant_name="t").model_dump(
        mode="json", exclude_computed_fields=True
    )
    principal = AuthenticatedPrincipal.model_validate({**payload, "token_use": "access"})
    assert principal.token_use is None
    assert not principal.is_runtime_session and not principal.is_internal_proxy


def test_predicates_follow_token_use_and_identity_kind():
    runtime = authenticated_principal_fixture(user_id="u", tenant_name="t", token_use="runtime_session")
    assert runtime.is_runtime_session and not runtime.is_internal_proxy and not runtime.is_machine
    proxy = authenticated_principal_fixture(user_id="u", tenant_name="t", token_use="internal_proxy")
    assert proxy.is_internal_proxy and not proxy.is_runtime_session
    machine = AuthenticatedPrincipal(
        identity=PrincipalRef(kind="service", provider="auth0", issuer="https://issuer/", subject="client"),
        tenant_name="t",
        token_use="client_credentials",
    )
    assert machine.is_machine and not machine.is_runtime_session

from fastapi.security import HTTPAuthorizationCredentials
import pytest

from app.endpoints.request_context import set_request_tool_context, set_resolved_request_tool_context
from framework.context.tool_context import clear_context, get_auth_principal, get_bearer_token
from framework.database.connection import get_current_tenant, set_current_tenant
from framework.identity.principal import DelegatedActor, PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


async def test_set_request_tool_context_binds_database_tenant_context():
    set_current_tenant(None)
    user = authenticated_principal_fixture(
        # ``dev|local-dev-user`` skips the Syncly Core API lookup so this
        # test stays hermetic — the dev-bypass branch in
        # ``require_tenant_admin_principal`` short-circuits to admin.
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="tester@example.com",
        tenant_name="syncly",
    )

    try:
        await set_request_tool_context(current_user=user, credentials=None)
        assert get_current_tenant() == "syncly"
        principal = get_auth_principal()
        assert principal is not None
        assert principal.principal_type == "user"
        assert principal.identity.subject == "dev|local-dev-user"
        assert principal.user_id == canonical_test_user_id("dev|local-dev-user")
        assert principal.tenant_name == "syncly"
        assert principal.token_use is None
    finally:
        clear_context()
        set_current_tenant(None)


async def test_set_request_tool_context_preserves_auth_service_principal_fields():
    set_current_tenant(None)
    identity = PrincipalRef(
        provider="agentflow-auth",
        issuer="https://auth.example.com",
        subject=canonical_test_user_id("auth0|user-1"),
        kind="human",
    )
    user = authenticated_principal_fixture(
        identity=identity,
        credential_identity=identity,
        email="tester@example.com",
        tenant_name="syncly",
        token_scopes=["accounts:read"],
        token_use="user_exchange",
        account_id="acct-1",
        authorized_account_id="root-acct",
        parent_account_id="parent-acct",
        root_account_id="root-acct",
        account_type="customer",
        role="admin",
        deployment_env="dev",
        token_claims={"account_id": "acct-1"},
    )

    try:
        await set_request_tool_context(current_user=user, credentials=None)
        principal = get_auth_principal()
        assert principal is not None
        assert principal.account_id == "acct-1"
        assert principal.authorized_account_id == "root-acct"
        assert principal.parent_account_id == "parent-acct"
        assert principal.root_account_id == "root-acct"
        assert principal.account_type == "customer"
        assert principal.role == "admin"
        assert principal.token_use == "user_exchange"
        assert principal.deployment_env == "dev"
        assert principal.token_scopes == ("accounts:read",)
        assert principal.token_claims == {"account_id": "acct-1"}
    finally:
        clear_context()
        set_current_tenant(None)


def test_delegated_service_token_is_not_forwarded_as_user_bearer():
    actor = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="auth0|user-1",
        kind="human",
    )
    principal = authenticated_principal_fixture(
        identity=actor,
        credential_identity=PrincipalRef(
            provider="agentflow-auth",
            issuer="https://auth.example.com",
            subject="agentflow_backend",
            kind="service",
        ),
        delegated_actor=DelegatedActor(identity=actor),
        tenant_name="syncly",
        token_use="user_exchange",
    )

    try:
        set_resolved_request_tool_context(
            current_user=principal,
            credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="delegated-service-jwt"),
            is_tenant_admin=False,
        )
        assert get_bearer_token() is None
    finally:
        clear_context()
        set_current_tenant(None)

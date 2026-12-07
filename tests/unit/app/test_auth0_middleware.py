from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, SecurityScopes
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest
from starlette.requests import Request

from app.endpoints.principal_guards import require_tenant_admin_principal
from app.middleware import auth0_middleware
import config.settings as config_settings
from framework.billing import usage_recording
from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.budget.providers import tenant_budget_context
from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
from framework.plugins import AuthPrincipal, ScopeRef, TenantMapping
from framework.plugins.registry import ProviderKind, plugin_registry
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _replace_provider(kind: ProviderKind, provider_id: str, provider: object) -> None:
    providers = plugin_registry.snapshot()
    plugin_registry.restore({**providers, kind: {**providers[kind], provider_id: provider}})


def _async_returning(value):
    """Stand in for an async principal factory that yields a fixed principal."""

    async def _factory(_request=None):
        return value

    return _factory


@pytest.fixture(autouse=True)
def _configured_auth0_issuer(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_ISSUER", "https://tenant.auth0.test/")


_LEGACY_CLAIM_KEY = "legacy"
_LEGACY_CLAIM_NAMESPACE = "https://legacy.test/"


def _configure_legacy_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth0_middleware, "AUTH0_LEGACY_CLAIM_KEY", _LEGACY_CLAIM_KEY)
    monkeypatch.setattr(auth0_middleware, "AUTH0_LEGACY_CLAIM_NAMESPACES", (_LEGACY_CLAIM_NAMESPACE,))


def _credentials() -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials="test-token")


def _machine_credentials() -> HTTPAuthorizationCredentials:
    token = auth0_middleware.jwt.encode(
        {"gty": "client-credentials", "sub": "svc-client@clients"}, key="", algorithm="none"
    )
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _request(headers: dict[str, str] | None = None) -> Request:
    encoded_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()
    ]
    return Request({"type": "http", "headers": encoded_headers})


def _runtime_snapshot_claims(*, provider: str) -> dict[str, object]:
    _ = provider
    return {
        "snapshot_id": "4fefc58a-c1ee-4b0f-a99b-f88ccdf3a29d",
        "session_family": "82e7cc41-5c89-44aa-9293-68804a9bd87b",
        "generation": 2,
        "context_digest": "a" * 64,
    }


def _install_runtime_snapshot(
    monkeypatch: pytest.MonkeyPatch,
    payload: object,
    *,
    include_budget_context: bool = True,
    scoped: bool = False,
) -> None:
    if isinstance(payload, dict):
        payload = dict(payload)
        payload["fallback"] = {"tenantLevel": not scoped}
        if scoped:
            # Identity/settings tests use the issued scoped-session shape. Scope
            # hierarchy revalidation itself is covered in test_runtime_auth.
            payload["scopePath"] = [{"provider": "runtime-provider", "scopeType": "account", "scopeId": "one"}]
            payload["scopePartitionEnforced"] = True
            payload["effectiveConfigDetail"] = {"resourceDecisions": []}
            monkeypatch.setattr(auth0_middleware, "_validate_runtime_snapshot_scope", AsyncMock())
    if include_budget_context and isinstance(payload, dict):
        payload = dict(payload)
        payload.setdefault(
            "budgetContext",
            tenant_budget_context("tenant-good").model_dump(mode="json", by_alias=True, exclude_none=True),
        )

    async def load_snapshot(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            snapshot_id=uuid.UUID("4fefc58a-c1ee-4b0f-a99b-f88ccdf3a29d"),
            context_document={"runtime": payload},
            canonical_partition_key="runtime-provider:account:demo-account",
            policy_revision=uuid.UUID("273d1472-0000-4000-8000-000000000053"),
            policy_digest="d46e73f8a1885d32d616a33f0341336bc5063f774f1e3330406b3bf7621be407",
        )

    monkeypatch.setattr(auth0_middleware, "_load_runtime_snapshot", load_snapshot)


def _principal(
    *, user_id: str = canonical_test_user_id("auth0|user-1"), tenant: str = "tenant-good"
) -> auth0_middleware.AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=user_id,
        email="user@example.com",
        tenant_name=tenant,
        name="User Name",
    )


@pytest.mark.protected_behavior("security-0158")
def test_extract_token_scopes_combines_standard_and_namespaced_permissions(monkeypatch):
    _configure_legacy_claims(monkeypatch)
    claims = {
        "scope": "agentflow:chat shared",
        "permissions": ["agentflow:conversations", "shared"],
        "https://useagentflow.co/permissions": ["agentflow:admin"],
        f"{_LEGACY_CLAIM_NAMESPACE}permissions": ["agentflow:branding:write"],
    }

    assert auth0_middleware._extract_token_scopes(claims) == [
        "agentflow:chat",
        "shared",
        "agentflow:conversations",
        "agentflow:admin",
        "agentflow:branding:write",
    ]


@pytest.mark.protected_behavior("security-0157")
def test_extract_token_scopes_accepts_nested_agentflow_permissions():
    assert auth0_middleware._extract_token_scopes(
        {"agentflow": {"permissions": ["agentflow:agent-identity:write"]}}
    ) == ["agentflow:agent-identity:write"]


@pytest.mark.protected_behavior("security-0152")
def test_authenticated_principal_requires_provider_neutral_user_id():
    principal = _principal(user_id="oidc|user-1")

    assert principal.identity.subject == "oidc|user-1"
    assert "auth0_user_id" not in principal.model_dump()

    with pytest.raises(ValidationError):
        AuthenticatedPrincipal(
            auth0_user_id=canonical_test_user_id("auth0|legacy"),
            tenant_name="tenant-good",
        )


class _FakeTenantMappingProvider:
    def __init__(self, *, tenant_name: str) -> None:
        self.tenant_name = tenant_name
        self.calls: list[tuple[AuthPrincipal, ScopeRef]] = []

    async def resolve_tenant_mapping(
        self,
        *,
        principal: AuthPrincipal,
        scope: ScopeRef | None = None,
    ) -> TenantMapping | None:
        if scope is None:
            return None
        self.calls.append((principal, scope))
        return TenantMapping(provider=scope.provider, scope=scope, tenant_name=self.tenant_name)


def _configure_auth_service(
    monkeypatch: pytest.MonkeyPatch,
    *,
    issuer: str = "https://auth.example.com/",
    audience: str = "https://api.useagentflow.co",
    jwks_url: str = "https://auth.example.com/.well-known/jwks.json",
) -> None:
    monkeypatch.setattr(auth0_middleware.settings, "AUTH_SERVICE_ISSUER", issuer)
    monkeypatch.setattr(auth0_middleware.settings, "AUTH_SERVICE_AUDIENCE", audience)
    monkeypatch.setattr(auth0_middleware.settings, "AUTH_SERVICE_JWKS_URL", jwks_url)
    monkeypatch.setattr(auth0_middleware.settings, "AUTH_SERVICE_ALGORITHMS", ["RS256"])
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})


def _auth_service_token(
    claims: dict,
    *,
    issuer: str = "https://auth.example.com/",
    audience: str = "https://api.useagentflow.co",
    kid: str = "auth-service-test-kid",
) -> tuple[str, dict]:
    from datetime import datetime, timedelta, timezone
    import json

    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    now = datetime.now(timezone.utc)
    payload = {
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + timedelta(minutes=5),
        **claims,
    }
    token = auth0_middleware.jwt.encode(payload, private_key, algorithm="RS256", headers={"kid": kid})
    return token, {"keys": [public_jwk]}


def _install_auth_service_jwks(monkeypatch: pytest.MonkeyPatch, jwks: dict) -> None:
    def fake_fetch_data(_self):
        return jwks

    monkeypatch.setattr(auth0_middleware.jwt.PyJWKClient, "fetch_data", fake_fetch_data)


@pytest.mark.protected_behavior("security-0186")
def test_get_jwks_client_for_issuer_reuses_cached_client_for_same_issuer(monkeypatch):
    class DummyClient:
        def __init__(self, url: str, **kwargs: object) -> None:
            self.url = url
            self.kwargs = kwargs

    monkeypatch.setattr(auth0_middleware.jwt, "PyJWKClient", DummyClient)
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})

    first = auth0_middleware._get_jwks_client_for_issuer("https://issuer-a.example.com/")
    second = auth0_middleware._get_jwks_client_for_issuer("https://issuer-a.example.com")

    assert first is second
    assert first.url == "https://issuer-a.example.com/.well-known/jwks.json"
    assert first.kwargs == {"cache_keys": True}


@pytest.mark.protected_behavior("security-0185")
def test_get_jwks_client_for_issuer_caches_by_issuer(monkeypatch):
    class DummyClient:
        def __init__(self, url: str, **kwargs: object) -> None:
            self.url = url
            self.kwargs = kwargs

    monkeypatch.setattr(auth0_middleware.jwt, "PyJWKClient", DummyClient)
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})

    first = auth0_middleware._get_jwks_client_for_issuer("https://issuer-a.example.com/")
    second = auth0_middleware._get_jwks_client_for_issuer("https://issuer-b.example.com/")

    assert first is not second
    assert first.url == "https://issuer-a.example.com/.well-known/jwks.json"
    assert second.url == "https://issuer-b.example.com/.well-known/jwks.json"


@pytest.mark.protected_behavior("security-0187")
def test_get_jwks_client_materializes_signing_key_once_per_kid(monkeypatch):
    import json

    from cryptography.hazmat.primitives.asymmetric import rsa
    import jwt as pyjwt
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "test-kid-1"
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    public_jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    jwks = {"keys": [public_jwk]}

    fetch_calls = {"count": 0}

    def fake_fetch_data(_self):
        fetch_calls["count"] += 1
        return jwks

    monkeypatch.setattr(pyjwt.PyJWKClient, "fetch_data", fake_fetch_data)
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})

    client = auth0_middleware._get_jwks_client_for_issuer("https://issuer.example.com/")

    token = pyjwt.encode({"sub": "user-1"}, private_key, algorithm="RS256", headers={"kid": kid})

    first_key = client.get_signing_key_from_jwt(token)
    second_key = client.get_signing_key_from_jwt(token)

    # cache_keys=True memoizes get_signing_key(kid): the same resolved PyJWK
    # instance is returned, so the cryptography RSA object is built only once
    # per kid rather than rebuilt from the full JWK set on every request.
    assert first_key is second_key
    assert fetch_calls["count"] == 1


@pytest.mark.protected_behavior("security-0207")
def test_parse_trusted_issuer_audiences_binds_audiences_to_issuers():
    entries = auth0_middleware._parse_trusted_issuer_audiences(
        "https://issuer-a.example.com/|api://a;api://a2, https://issuer-b.example.com/|api://b",
        setting_name="AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES",
    )

    assert entries == [
        auth0_middleware.Auth0TrustEntry(
            issuer="https://issuer-a.example.com/",
            audiences=("api://a", "api://a2"),
        ),
        auth0_middleware.Auth0TrustEntry(issuer="https://issuer-b.example.com/", audiences=("api://b",)),
    ]


@pytest.mark.protected_behavior("security-0208")
def test_parse_trusted_issuer_audiences_rejects_unpaired_config():
    with pytest.raises(HTTPException) as exc_info:
        auth0_middleware._parse_trusted_issuer_audiences(
            "https://issuer-a.example.com/",
            setting_name="AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES",
        )

    assert exc_info.value.status_code == 503
    assert "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES" in str(exc_info.value.detail)


@pytest.mark.protected_behavior("security-0223")
async def test_verify_machine_token_uses_audiences_bound_to_matching_issuer(monkeypatch):
    seen: dict[str, object] = {}

    class DummyClient:
        def __init__(self, url: str, **kwargs: object) -> None:
            seen["jwks_url"] = url
            seen["jwks_kwargs"] = kwargs

        def get_signing_key_from_jwt(self, token: str) -> SimpleNamespace:
            seen["signing_token"] = token
            return SimpleNamespace(key="public-key")

    async def fake_run_with_timeout(callback, **_kwargs):
        return callback()

    def fake_decode(token, key="", **kwargs):
        if kwargs.get("options", {}).get("verify_signature") is False:
            return {"iss": "https://agentflow.example.com/"}
        seen["decode"] = {"token": token, "key": key, **kwargs}
        return {
            "iss": "https://agentflow.example.com/",
            "aud": "https://api.useagentflow.co",
            "sub": "svc-client@clients",
            "gty": "client-credentials",
        }

    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES",
        "https://contoso.example.com/|https://agent.staging.contoso.example,"
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )
    monkeypatch.setattr(auth0_middleware.jwt, "PyJWKClient", DummyClient)
    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)
    monkeypatch.setattr(auth0_middleware, "run_with_timeout", fake_run_with_timeout)
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})

    claims = await auth0_middleware._verify_machine_token("token-value")

    assert claims["sub"] == "svc-client@clients"
    assert seen["jwks_url"] == "https://agentflow.example.com/.well-known/jwks.json"
    assert seen["decode"]["audience"] == ["https://api.useagentflow.co"]
    assert seen["decode"]["issuer"] == "https://agentflow.example.com/"


@pytest.mark.protected_behavior("security-0195")
@pytest.mark.parametrize(
    "payload",
    [
        {"sub": "svc-client@clients", "gty": "client-credentials"},
        {"sub": "svc-client@clients", "gty": "client_credentials"},
        {"sub": "svc-client@clients"},
        {"sub": "svc-client", "gty": "client_credentials"},
    ],
)
def test_machine_token_payload_accepts_auth_service_client_credentials_shape(payload):
    assert auth0_middleware._is_machine_token_payload(payload)


@pytest.mark.protected_behavior("security-0196")
def test_machine_token_payload_rejects_user_subject_without_machine_grant():
    assert not auth0_middleware._is_machine_token_payload(
        {"sub": canonical_test_user_id("auth0|user-1"), "gty": "authorization_code"}
    )


@pytest.mark.protected_behavior("security-0224")
async def test_verify_user_token_rejects_untrusted_issuer_without_fetching_jwks(monkeypatch):
    def fail_jwks_client(_url: str, **_kwargs: object):
        raise AssertionError("untrusted issuers must not trigger JWKS fetch")

    def fake_decode(_token, **kwargs):
        if kwargs.get("options", {}).get("verify_signature") is False:
            return {"iss": "https://unknown.example.com/"}
        raise AssertionError("trusted decode should not be attempted")

    monkeypatch.setattr(
        auth0_middleware.settings,
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES",
        "https://contoso.example.com/|https://dev.api.contoso.example/,"
        "https://agentflow.example.com/|https://api.useagentflow.co",
    )
    monkeypatch.setattr(auth0_middleware.jwt, "PyJWKClient", fail_jwks_client)
    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_decode)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._verify_user_token("token-value")

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid user token"


@pytest.mark.protected_behavior("security-0169")
async def test_get_current_user_accepts_auth_service_user_token(monkeypatch):
    from config.settings import settings
    from framework.context.tool_context import clear_context, get_tenant_context
    from framework.database import connection

    monkeypatch.setattr(settings, "AGENTFLOW_TENANT_ROUTING_MODE", "context")
    previous_tenant = connection.get_current_tenant()

    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            "given_name": "Ada",
            "family_name": "Lovelace",
            "token_use": "UsEr_ExChAnGe",
            "tenant": "tenant-good",
            "account_id": "acct-1",
            "authorized_account_id": "root-acct",
            "role": "admin",
            "deployment_env": "dev",
            "scope": "agentflow:chat accounts:read",
            "permissions": ["accounts:read", "accounts:write"],
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)

    async def fail_auth0_user_verification(_token: str) -> dict:
        raise AssertionError("auth-service tokens must not fall back to Auth0 user verification")

    seen: list[str | None] = []
    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fail_auth0_user_verification)

    def bind_database_tenant(name):
        seen.append(name)
        return connection.set_current_tenant(name)

    monkeypatch.setattr(auth0_middleware, "set_current_tenant", bind_database_tenant)

    try:
        principal = await auth0_middleware.get_current_user(
            _request(),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        )
        tenant_context = get_tenant_context()
        assert connection.require_resolved_tenant_name() == "tenant-good"
    finally:
        clear_context()
        connection.set_current_tenant(previous_tenant)

    assert principal.principal_kind == "human"
    assert principal.identity.subject == canonical_test_user_id("auth0|user-1")
    assert principal.credential_identity.subject == canonical_test_user_id("auth0|user-1")
    assert principal.name == "User Name"
    assert principal.tenant_name == "tenant-good"
    assert principal.account_id == "acct-1"
    assert principal.authorized_account_id == "root-acct"
    assert principal.role == "admin"
    assert principal.deployment_env == "dev"
    assert principal.token_use == "user_exchange"
    assert principal.token_scopes == ("agentflow:chat", "accounts:read", "accounts:write")
    assert seen == ["tenant-good"]
    assert tenant_context == ("tenant-good", principal.user_id)


@pytest.mark.protected_behavior("security-0159")
async def test_get_current_principal_accepts_auth_service_machine_without_snc_headers(monkeypatch):
    from framework.context.tool_context import clear_context, get_tenant_context

    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": "svc-client@clients",
            "azp": "svc-client-id",
            "client_id": "svc-client-id",
            "token_use": "client_credentials",
            "tenant": "tenant-good",
            "account_id": "acct-1",
            "client_type": "service_key",
            "permissions": ["agentflow:conversations"],
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)

    async def fail_legacy_machine_verification(_token: str) -> dict:
        raise AssertionError("auth-service machine tokens must not use legacy Auth0 M2M verification")

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fail_legacy_machine_verification)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    try:
        principal = await auth0_middleware.get_current_principal(
            _request(),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        )
        tenant_context = get_tenant_context()
    finally:
        clear_context()

    assert principal.principal_kind == "service"
    assert principal.identity.subject == "svc-client@clients"
    assert principal.auth0_client_id == "svc-client-id"
    assert principal.credential_identity.subject == "svc-client@clients"
    assert principal.tenant_name == "tenant-good"
    assert principal.account_id == "acct-1"
    assert principal.token_scopes == ("agentflow:conversations",)
    assert tenant_context == ("tenant-good", principal.user_id)


@pytest.mark.protected_behavior("security-0177")
async def test_get_current_user_rejects_auth_service_machine_token_on_user_path(monkeypatch):
    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": "svc-client@clients",
            "token_use": "client_credentials",
            "tenant": "tenant-good",
            "permissions": ["agentflow:conversations"],
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)

    async def fail_auth0_user_verification(_token: str) -> dict:
        raise AssertionError("auth-service machine token must not fall back to Auth0 user verification")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fail_auth0_user_verification)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(
            _request(), HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == auth0_middleware.MACHINE_TOKEN_ON_USER_PATH_DETAIL


@pytest.mark.protected_behavior("security-0192")
async def test_invalid_auth_service_token_does_not_fallback_to_auth0(monkeypatch):
    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": canonical_test_user_id("auth0|user-1"),
            "token_use": "user_exchange",
            "tenant": "tenant-good",
        },
        audience="https://wrong-audience.example.com",
    )
    _install_auth_service_jwks(monkeypatch, jwks)

    async def fail_auth0_user_verification(_token: str) -> dict:
        raise AssertionError("invalid auth-service tokens must fail closed without Auth0 fallback")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fail_auth0_user_verification)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(
            _request(), HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid auth-service token"


@pytest.mark.protected_behavior("security-0184")
async def test_get_current_user_uses_legacy_auth0_when_issuer_does_not_match_auth_service(monkeypatch):
    _configure_auth_service(monkeypatch)
    token, _jwks = _auth_service_token(
        {
            "sub": canonical_test_user_id("auth0|legacy-user"),
            "tenant": "tenant-good",
        },
        issuer="https://legacy-auth0.example.com/",
    )

    async def fake_verify_user_token(_token: str) -> dict:
        assert _token == token
        return {
            "sub": canonical_test_user_id("auth0|legacy-user"),
            "email": "legacy@example.com",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant_id": "account-a",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    principal = await auth0_middleware.get_current_user(
        _request(),
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
    )

    assert principal.principal_kind == "human"
    assert principal.identity.subject == canonical_test_user_id("auth0|legacy-user")
    assert principal.email == "legacy@example.com"
    assert principal.account_id == "account-a"


@pytest.mark.protected_behavior("security-0178")
async def test_get_current_user_rejects_invalid_tenant_claim(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant.with.dot",
        }

    def fail_if_set_tenant_called(_tenant_name: str | None) -> None:
        raise AssertionError("set_current_tenant should not be called for invalid tenant claims")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", fail_if_set_tenant_called)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_request(), _credentials())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "User account has an invalid tenant mapping. Contact your administrator."


@pytest.mark.protected_behavior("security-0175")
async def test_get_current_user_fails_closed_when_tenant_context_set_fails(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    def failing_set_current_tenant(_tenant_name: str | None) -> None:
        raise ValueError("contextvar failure")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", failing_set_current_tenant)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_request(), _credentials())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Unable to initialize tenant context for this request."


@pytest.mark.protected_behavior("security-0172")
@pytest.mark.parametrize("permissions", [[], ["agentflow:admin"]])
async def test_get_current_user_authorizes_from_primary_permissions_with_a_legacy_tenant_claim(
    monkeypatch, permissions
):
    # A tenant can still arrive under the old namespace while permissions use the issuer's primary namespace.
    _configure_legacy_claims(monkeypatch)
    monkeypatch.setattr(auth0_middleware, "AUTH0_CLAIM_NAMESPACE", "https://useagentflow.co/")
    monkeypatch.setattr(auth0_middleware, "AUTH0_KEY_PREFIX", "https://useagentflow.co/")

    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            "given_name": "Ada",
            "family_name": "Lovelace",
            "firstName": "Unsupported",
            "lastName": "Alias",
            f"{_LEGACY_CLAIM_NAMESPACE}tenant": "tenant-good",
            "https://useagentflow.co/permissions": permissions,
            "https://untrusted.example/permissions": ["agentflow:admin"],
        }

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(_request(), _credentials())

    assert user.identity.subject == canonical_test_user_id("auth0|user-1")
    assert user.email == "user@example.com"
    assert user.name == "User Name"
    assert user.tenant_name == "tenant-good"
    assert user.token_scopes == tuple(permissions)
    assert seen == ["tenant-good"]
    if permissions:
        await require_tenant_admin_principal(user, detail="Tenant admin required.")
    else:
        with pytest.raises(HTTPException) as failure:
            await require_tenant_admin_principal(user, detail="Tenant admin required.")
        assert failure.value.status_code == 403
        assert failure.value.detail == "Tenant admin required."


@pytest.mark.protected_behavior("security-0146")
async def test_auth0_user_token_uses_verified_subject_as_canonical_user_id(monkeypatch, _reset_usage_context):
    from framework.context.tool_context import get_tenant_context
    from framework.observability.usage_context import get_usage_principal_id

    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|subject-user"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}user_id": "external-product-row",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_user_id": "external-product-actor",
            "user_id": "top-level-product-row",
            "actor_user_id": "top-level-product-actor",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    try:
        user = await auth0_middleware.get_current_user(_request(), _credentials())
        tenant_context = get_tenant_context()
    finally:
        pass

    assert user.identity.subject == canonical_test_user_id("auth0|subject-user")
    assert user.credential_identity.subject == canonical_test_user_id("auth0|subject-user")
    assert get_usage_principal_id() == user.user_id
    assert tenant_context == ("tenant-good", user.user_id)


@pytest.mark.protected_behavior("security-0145")
@pytest.mark.parametrize("invalid_subject", ["", "   ", " auth0|subject-user "])
async def test_auth0_user_token_rejects_invalid_authenticated_subject(
    monkeypatch,
    _reset_usage_context,
    invalid_subject: str,
):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": invalid_subject,
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_request(), _credentials())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid token: missing user ID"


@pytest.mark.protected_behavior("security-0176")
async def test_get_current_user_ignores_scope_tenant_override_when_mapping_provider_default(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "contoso",
        }

    provider = _FakeTenantMappingProvider(tenant_name="contoso_sandbox")
    snapshot = plugin_registry.snapshot()
    seen: list[str | None] = []

    try:
        _replace_provider("tenant_mapping", "contoso", provider)
        monkeypatch.setattr(config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "default")
        monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
        monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda tenant: seen.append(tenant))

        user = await auth0_middleware.get_current_user(
            _request(
                {
                    "snc-tenant": "contoso_sandbox",
                    "x-agentflow-scope-id": "b7d19994-61cb-4939-85fe-19b2306a21df",
                    "x-agentflow-scope-provider": "contoso",
                    "x-agentflow-scope-type": "product",
                }
            ),
            _credentials(),
        )
    finally:
        plugin_registry.restore(snapshot)

    assert user.tenant_name == "contoso"
    assert seen == ["contoso"]
    assert provider.calls == []


@pytest.mark.protected_behavior("security-0171")
async def test_get_current_user_applies_verified_scope_tenant_override(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "contoso",
        }

    provider = _FakeTenantMappingProvider(tenant_name="contoso_sandbox")
    snapshot = plugin_registry.snapshot()
    seen: list[str | None] = []

    try:
        _replace_provider("tenant_mapping", "contoso", provider)
        monkeypatch.setattr(config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "contoso")
        monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
        monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda tenant: seen.append(tenant))

        user = await auth0_middleware.get_current_user(
            _request(
                {
                    "snc-tenant": "contoso_sandbox",
                    "x-agentflow-scope-id": "b7d19994-61cb-4939-85fe-19b2306a21df",
                    "x-agentflow-scope-provider": "contoso",
                    "x-agentflow-scope-type": "product",
                }
            ),
            _credentials(),
        )
    finally:
        plugin_registry.restore(snapshot)

    assert user.tenant_name == "contoso_sandbox"
    assert seen == ["contoso_sandbox"]
    assert len(provider.calls) == 1
    principal, scope = provider.calls[0]
    assert principal.tenant_name == "contoso"
    assert principal.metadata["source_token"] == "test-token"
    assert scope == ScopeRef(
        provider="contoso",
        scope_type="product",
        scope_id="b7d19994-61cb-4939-85fe-19b2306a21df",
    )


@pytest.mark.protected_behavior("security-0181")
async def test_get_current_user_requires_scope_headers_when_external_mapping_provider_configured(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "contoso",
        }

    provider = _FakeTenantMappingProvider(tenant_name="contoso_sandbox")
    snapshot = plugin_registry.snapshot()

    try:
        _replace_provider("tenant_mapping", "contoso", provider)
        monkeypatch.setattr(config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "contoso")
        monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
        monkeypatch.setattr(
            auth0_middleware,
            "set_current_tenant",
            lambda _tenant: (_ for _ in ()).throw(AssertionError("tenant context should not be set")),
        )

        with pytest.raises(HTTPException) as exc_info:
            await auth0_middleware.get_current_user(
                _request({"snc-tenant": "contoso_sandbox"}),
                _credentials(),
            )
    finally:
        plugin_registry.restore(snapshot)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Tenant override requires selected scope headers."
    assert provider.calls == []


@pytest.mark.protected_behavior("security-0179")
async def test_get_current_user_rejects_scope_tenant_override_mismatch(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "contoso",
        }

    provider = _FakeTenantMappingProvider(tenant_name="other_tenant")
    snapshot = plugin_registry.snapshot()

    try:
        _replace_provider("tenant_mapping", "contoso", provider)
        monkeypatch.setattr(config_settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "contoso")
        monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
        monkeypatch.setattr(
            auth0_middleware,
            "set_current_tenant",
            lambda _tenant: (_ for _ in ()).throw(AssertionError("tenant context should not be set")),
        )

        with pytest.raises(HTTPException) as exc_info:
            await auth0_middleware.get_current_user(
                _request(
                    {
                        "snc-tenant": "contoso_sandbox",
                        "x-agentflow-scope-id": "b7d19994-61cb-4939-85fe-19b2306a21df",
                        "x-agentflow-scope-provider": "contoso",
                        "x-agentflow-scope-type": "product",
                    }
                ),
                _credentials(),
            )
    finally:
        plugin_registry.restore(snapshot)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Requested tenant override is not authorized for the selected scope."


@pytest.mark.protected_behavior("security-0170")
async def test_get_current_user_accepts_optional_profile_claims(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "given_name": "Ada",
            "family_name": "Lovelace",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    seen: dict[str, object] = {}

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen["tenant"] = tenant_name

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(_request(), _credentials())

    assert user.identity.subject == canonical_test_user_id("auth0|user-1")
    assert user.email is None
    assert user.name == "Ada Lovelace"
    assert user.tenant_name == "tenant-good"
    assert seen["tenant"] == "tenant-good"


@pytest.mark.protected_behavior("security-0180")
async def test_get_current_user_rejects_when_user_verification_fails(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Invalid user token")

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_request(), _credentials())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid user token"


@pytest.mark.protected_behavior("security-0163")
async def test_get_current_principal_rejects_machine_token_without_required_headers(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(_request(), _machine_credentials())

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token is missing required tenant claim."


@pytest.mark.protected_behavior("security-0162")
async def test_get_current_principal_rejects_invalid_machine_tenant_header(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "bad.tenant",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "bad.tenant", "snc-userid": "svc-client@clients"}),
            _machine_credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token includes an invalid tenant claim."


@pytest.mark.protected_behavior("security-0165")
async def test_get_current_principal_requires_machine_token_tenant_claim(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "tenant-good", "snc-userid": "svc-client@clients"}),
            _machine_credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token is missing required tenant claim."


@pytest.mark.protected_behavior("security-0144")
async def test_auth0_machine_token_accepts_signed_delegated_actor(monkeypatch, _reset_usage_context):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "trusted-control-plane@clients",
            "gty": "client-credentials",
            "scope": "agentflow:delegate agentflow:conversations",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_user_id": "auth0|user-1",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_issuer": "https://users.example.com/",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_provider": "auth0",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    principal = await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good"}),
        _machine_credentials(),
        SecurityScopes(scopes=["agentflow:conversations"]),
    )

    assert principal.identity == PrincipalRef(
        provider="auth0",
        issuer="https://users.example.com",
        subject="auth0|user-1",
        kind="human",
    )
    assert principal.credential_identity == PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="trusted-control-plane@clients",
        kind="service",
    )
    assert principal.delegated_actor is not None
    assert principal.principal_kind == "human"
    assert principal.credential_identity.subject == "trusted-control-plane@clients"


@pytest.mark.protected_behavior("security-0143")
async def test_auth0_machine_delegation_requires_dedicated_scope(monkeypatch):
    claims = {
        "sub": "trusted-control-plane@clients",
        "gty": "client-credentials",
        "scope": "agentflow:conversations",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_user_id": "auth0|user-1",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_issuer": "https://users.example.com/",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_provider": "auth0",
    }

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._get_machine_principal(_request(), "token", claims=claims)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token is missing required delegation scope: agentflow:delegate"


@pytest.mark.protected_behavior("security-0142")
async def test_auth0_machine_delegation_rejects_partial_actor_claims(monkeypatch):
    claims = {
        "sub": "trusted-control-plane@clients",
        "gty": "client-credentials",
        "scope": "agentflow:delegate agentflow:conversations",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}actor_user_id": "auth0|user-1",
    }

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._get_machine_principal(_request(), "token", claims=claims)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token includes incomplete delegated actor claims."


@pytest.mark.protected_behavior("security-0164")
async def test_get_current_principal_rejects_mismatched_machine_tenant_claim(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-from-token",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "tenant-from-header", "snc-userid": "svc-client@clients"}),
            _machine_credentials(),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Machine token tenant claim does not match snc-tenant header."


@pytest.mark.protected_behavior("security-0160")
async def test_get_current_principal_accepts_machine_with_claim_only_tenant(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            "scope": "agentflow:m2m",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    principal = await auth0_middleware.get_current_principal(
        _request(),
        _machine_credentials(),
    )

    assert principal.principal_kind == "service"
    assert principal.identity.subject == "svc-client@clients"
    assert principal.email is None
    assert principal.name == "svc-client-id"
    assert principal.tenant_name == "tenant-good"
    assert principal.credential_identity.subject == "svc-client@clients"
    assert seen == ["tenant-good"]


@pytest.mark.protected_behavior("security-0149")
def test_auth_service_token_classification_rejects_unknown_and_contradictory_kinds():
    with pytest.raises(HTTPException, match="unsupported token_use"):
        auth0_middleware._auth_service_principal_type(
            {"sub": "svc", "token_use": "service", "principal_type": "service"}
        )

    with pytest.raises(HTTPException, match="contradictory machine"):
        auth0_middleware._auth_service_principal_type(
            {"sub": "svc", "token_use": "client_credentials", "principal_type": "user"}
        )


@pytest.mark.protected_behavior("security-0167")
async def test_get_current_principal_uses_user_path_when_user_token_is_valid(monkeypatch):
    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    async def fail_machine_verification(_token: str) -> dict:
        raise AssertionError("_verify_machine_token should not be called for valid user tokens")

    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fail_machine_verification)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    principal = await auth0_middleware.get_current_principal(_request(), _credentials())

    assert principal.principal_kind == "human"
    assert principal.identity.subject == canonical_test_user_id("auth0|user-1")
    assert principal.tenant_name == "tenant-good"
    assert seen == ["tenant-good"]


@pytest.mark.protected_behavior("security-0168")
async def test_get_current_principal_verifies_machine_token_exactly_once(monkeypatch):
    """A machine token is routed by its unverified claims and verified once.

    Previously every request verified as a user first and re-verified as a
    machine on failure (two JWKS lookups + two decodes for every machine
    call). The unverified ``gty``/``sub`` peek now selects the machine
    verifier directly, so ``_verify_user_token`` is never called and the
    machine token is verified a single time.
    """
    verify_calls: list[str] = []

    def fake_unverified_decode(_token, **kwargs):
        assert kwargs["options"]["verify_signature"] is False
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    async def fake_verify_user_token(_token: str) -> dict:
        raise AssertionError("_verify_user_token must not run for a machine-classified token")

    async def fake_verify_machine_token(_token: str) -> dict:
        verify_calls.append("machine")
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_unverified_decode)
    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    principal = await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good", "snc-userid": "svc-client@clients"}),
        _credentials(),
    )

    assert principal.principal_kind == "service"
    assert principal.identity.subject == "svc-client@clients"
    assert principal.credential_identity.subject == "svc-client@clients"
    assert verify_calls == ["machine"]


@pytest.mark.protected_behavior("security-0161")
async def test_get_current_principal_machine_token_surfaces_machine_failure_once(monkeypatch):
    """A machine-classified token that fails machine verification surfaces that
    exception directly, without first attempting (and discarding) user
    verification."""

    def fake_unverified_decode(_token, **_kwargs):
        return {"sub": "svc-client@clients", "gty": "client-credentials"}

    async def fake_verify_user_token(_token: str) -> dict:
        raise AssertionError("_verify_user_token must not run for a machine-classified token")

    async def fake_verify_machine_token(_token: str) -> dict:
        raise HTTPException(status_code=401, detail="Machine token has expired")

    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_unverified_decode)
    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_principal(
            _request({"snc-tenant": "tenant-good", "snc-userid": "svc-client@clients"}),
            _credentials(),
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Machine token has expired"


@pytest.mark.protected_behavior("security-0166")
async def test_get_current_principal_user_token_uses_user_path_after_unverified_peek(monkeypatch):
    """A non-machine unverified payload still resolves through the user path,
    and the machine verifier is never consulted for a valid user token."""

    def fake_unverified_decode(_token, **_kwargs):
        return {"sub": canonical_test_user_id("auth0|user-1")}

    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    async def fail_machine_verification(_token: str) -> dict:
        raise AssertionError("_verify_machine_token should not be called for valid user tokens")

    monkeypatch.setattr(auth0_middleware.jwt, "decode", fake_unverified_decode)
    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fail_machine_verification)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    principal = await auth0_middleware.get_current_principal(_request(), _credentials())

    assert principal.principal_kind == "human"
    assert principal.identity.subject == canonical_test_user_id("auth0|user-1")
    assert principal.tenant_name == "tenant-good"


@pytest.mark.protected_behavior("security-0210")
@pytest.mark.parametrize("claims", [None, {"sub": "auth0|user-1"}], ids=["undecodable", "user"])
async def test_rejected_user_credential_cannot_retry_under_machine_trust(monkeypatch, claims):
    """An undecodable/user credential preserves its verifier's exact refusal and never gains machine trust."""
    refusal = HTTPException(401, "Invalid user token")

    def peek(_token, **_kwargs):
        if claims is None:
            raise auth0_middleware.jwt.DecodeError("not a jwt")
        return claims

    async def reject_user(_token):
        raise refusal

    async def unexpected_machine(_token):
        pytest.fail("A rejected user credential entered machine verification")

    monkeypatch.setattr(auth0_middleware.jwt, "decode", peek)
    monkeypatch.setattr(auth0_middleware, "_verify_user_token", reject_user)
    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", unexpected_machine)
    with pytest.raises(HTTPException) as caught:
        await auth0_middleware.get_current_principal(_request(), _credentials())
    assert (caught.value.status_code, caught.value.detail) == (401, "Invalid user token")
    assert caught.value is refusal


@pytest.mark.protected_behavior("security-0190")
async def test_get_optional_user_returns_none_without_credentials(monkeypatch):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    assert await auth0_middleware.get_optional_user(_request(), None) is None


@pytest.mark.protected_behavior("security-0189")
async def test_get_optional_user_returns_dev_user_when_bypass_enabled_without_credentials(monkeypatch):
    expected_dev_user = _principal(user_id=canonical_test_user_id("dev|local-user"), tenant="dev-tenant")
    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", _async_returning(expected_dev_user))
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_optional_user(_request(), None)

    assert user == expected_dev_user
    assert seen == ["dev-tenant"]


@pytest.mark.protected_behavior("security-0188")
async def test_get_optional_user_dev_bypass_ignores_service_tier_lookup_failure(monkeypatch):
    from framework.llm.service_tier import clear_tenant_service_tier
    from framework.services import tenant_config_service

    expected_dev_user = _principal(user_id=canonical_test_user_id("dev|local-user"), tenant="dev-tenant")

    async def _get_tenant_service_tier() -> str | None:
        raise RuntimeError("tenant context unavailable")

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", _async_returning(expected_dev_user))
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _tenant_name: None)
    monkeypatch.setattr(tenant_config_service, "get_tenant_service_tier", _get_tenant_service_tier)
    monkeypatch.setattr("app.middleware.auth0_middleware.get_tenant_service_tier", _get_tenant_service_tier)

    try:
        user = await auth0_middleware.get_optional_user(_request(), None)
    finally:
        clear_tenant_service_tier()

    assert user == expected_dev_user


@pytest.mark.protected_behavior("security-0191")
async def test_get_optional_user_uses_get_current_user_when_credentials_present(monkeypatch):
    expected_user = _principal()

    async def fake_get_current_user(
        _request: Request,
        _credentials: HTTPAuthorizationCredentials | None,
    ) -> auth0_middleware.AuthenticatedPrincipal:
        return expected_user

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "get_current_user", fake_get_current_user)

    user = await auth0_middleware.get_optional_user(_request(), _credentials())
    assert user == expected_user


@pytest.mark.protected_behavior("security-0182")
@pytest.mark.parametrize("headers", [{}, {"X-AgentFlow-Eval-Environment": "generic"}])
async def test_get_current_user_returns_dev_user_when_bypass_enabled_and_no_credentials(monkeypatch, headers):
    expected_dev_user = _principal(user_id=canonical_test_user_id("dev|local-user"), tenant="dev-tenant")
    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", _async_returning(expected_dev_user))
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(_request(headers), None)

    assert user == expected_dev_user
    assert seen == ["dev-tenant"]


@pytest.mark.protected_behavior("security-0173")
async def test_get_current_user_dev_bypass_honors_identity_headers_in_local_dev(monkeypatch):
    seen: list[str | None] = []

    def capture_set_current_tenant(tenant_name: str | None) -> None:
        seen.append(tenant_name)

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setenv("DEV_TENANT_NAME", "dev-tenant")
    monkeypatch.setattr(auth0_middleware, "local_development_features_enabled", lambda: True)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", capture_set_current_tenant)

    user = await auth0_middleware.get_current_user(
        _request({"snc-tenant": "runtime_demo_tenant", "snc-userid": "auth0|runtime-user"}),
        None,
    )

    assert user.tenant_name == "runtime_demo_tenant"
    assert user.identity.subject == "auth0|runtime-user"
    assert seen == ["runtime_demo_tenant"]


@pytest.mark.protected_behavior("security-0174")
@pytest.mark.parametrize("header_name", ["x-agentflow-tenant", "x-agentflow-user-id", "snc-tenant", "snc-userid"])
async def test_get_current_user_dev_bypass_rejects_padded_identity_header(monkeypatch, header_name):
    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setenv("DEV_TENANT_NAME", "dev-tenant")
    monkeypatch.setattr(auth0_middleware, "local_development_features_enabled", lambda: True)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_request({header_name: " padded "}), None)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == f"{header_name} header must be a non-empty string without padding."


@pytest.mark.protected_behavior("security-0203")
def test_parse_special_keys_extracts_agentflow_claims():
    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant_id": "tenant-id-1",
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["sub"] == canonical_test_user_id("auth0|user-1")
    assert parsed["agentflow"] == {"tenant": "tenant-good", "tenant_id": "tenant-id-1"}
    assert f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant" not in parsed
    assert f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant_id" not in parsed


@pytest.mark.protected_behavior("security-0202")
def test_parse_special_keys_accepts_namespace_without_trailing_slash(monkeypatch):
    monkeypatch.setattr(auth0_middleware, "AUTH0_CLAIM_NAMESPACE", "https://tenant.example.com")
    monkeypatch.setattr(auth0_middleware, "AUTH0_KEY_PREFIX", "https://tenant.example.com/")

    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        "https://tenant.example.com/tenant": "tenant-good",
        "https://tenant.example.com/tenant_id": "tenant-id-1",
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["agentflow"] == {"tenant": "tenant-good", "tenant_id": "tenant-id-1"}
    assert "https://tenant.example.com/tenant" not in parsed
    assert "https://tenant.example.com/tenant_id" not in parsed


@pytest.mark.protected_behavior("security-0204")
def test_parse_special_keys_ignores_legacy_claims_when_not_configured(monkeypatch):
    monkeypatch.setattr(auth0_middleware, "AUTH0_LEGACY_CLAIM_KEY", None)
    monkeypatch.setattr(auth0_middleware, "AUTH0_LEGACY_CLAIM_NAMESPACES", ())
    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        f"{_LEGACY_CLAIM_NAMESPACE}tenant": "tenant-legacy",
        _LEGACY_CLAIM_KEY: {"tenant_id": "tenant-id-legacy"},
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["agentflow"] == {}
    assert parsed[f"{_LEGACY_CLAIM_NAMESPACE}tenant"] == "tenant-legacy"


@pytest.mark.protected_behavior("security-0201")
def test_parse_special_keys_accepts_configured_legacy_namespace(monkeypatch):
    _configure_legacy_claims(monkeypatch)
    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        f"{_LEGACY_CLAIM_NAMESPACE}tenant": "tenant-good",
        f"{_LEGACY_CLAIM_NAMESPACE}tenant_id": "tenant-id-1",
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["agentflow"] == {"tenant": "tenant-good", "tenant_id": "tenant-id-1"}
    assert f"{_LEGACY_CLAIM_NAMESPACE}tenant" not in parsed
    assert f"{_LEGACY_CLAIM_NAMESPACE}tenant_id" not in parsed


@pytest.mark.protected_behavior("security-0200")
def test_parse_special_keys_accepts_configured_legacy_claim_object(monkeypatch):
    _configure_legacy_claims(monkeypatch)
    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        _LEGACY_CLAIM_KEY: {"tenant": "tenant-good", "tenant_id": "tenant-id-1"},
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["agentflow"] == {"tenant": "tenant-good", "tenant_id": "tenant-id-1"}


@pytest.mark.protected_behavior("security-0205")
def test_parse_special_keys_preserves_primary_claim_object_precedence_over_legacy_claims(monkeypatch):
    _configure_legacy_claims(monkeypatch)
    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        "agentflow": {"tenant": "tenant-primary", "tenant_id": "tenant-id-primary"},
        _LEGACY_CLAIM_KEY: {"tenant": "tenant-legacy", "tenant_id": "tenant-id-legacy", "role": "admin"},
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["agentflow"] == {
        "tenant": "tenant-primary",
        "tenant_id": "tenant-id-primary",
        "role": "admin",
    }


@pytest.mark.protected_behavior("security-0206")
def test_parse_special_keys_preserves_primary_namespace_precedence_over_legacy_namespace(monkeypatch):
    _configure_legacy_claims(monkeypatch)
    payload = {
        "sub": canonical_test_user_id("auth0|user-1"),
        f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-primary",
        f"{_LEGACY_CLAIM_NAMESPACE}tenant": "tenant-legacy",
        f"{_LEGACY_CLAIM_NAMESPACE}tenant_id": "tenant-id-legacy",
    }

    parsed = auth0_middleware.parse_special_keys(payload)

    assert parsed["agentflow"] == {"tenant": "tenant-primary", "tenant_id": "tenant-id-legacy"}
    assert f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant" not in parsed
    assert f"{_LEGACY_CLAIM_NAMESPACE}tenant" not in parsed
    assert f"{_LEGACY_CLAIM_NAMESPACE}tenant_id" not in parsed


@pytest.mark.protected_behavior("security-0156")
def test_extract_machine_token_tenant_accepts_namespace_without_trailing_slash(monkeypatch):
    monkeypatch.setattr(auth0_middleware, "AUTH0_CLAIM_NAMESPACE", "https://tenant.example.com")
    monkeypatch.setattr(auth0_middleware, "AUTH0_KEY_PREFIX", "https://tenant.example.com/")

    claims = {
        "sub": "svc-client@clients",
        "gty": "client-credentials",
        "https://tenant.example.com/tenant": "tenant-good",
    }

    assert auth0_middleware._extract_machine_token_tenant(claims) == "tenant-good"


# ---------------------------------------------------------------------------
# Usage attribution from the canonical authenticated-principal ContextVar.
# ---------------------------------------------------------------------------


@pytest.fixture
def _reset_usage_context():
    """Clear the single authenticated-principal context around each test."""
    from framework.context.tool_context import clear_context

    clear_context()
    try:
        yield
    finally:
        pass


@pytest.fixture
def _reset_service_tier_context():
    from framework.llm.service_tier import clear_tenant_service_tier

    clear_tenant_service_tier()
    try:
        yield
    finally:
        clear_tenant_service_tier()


@pytest.mark.protected_behavior("security-0222")
async def test_user_token_sets_usage_context_to_human(monkeypatch, _reset_usage_context):
    """A real user Auth0 token populates ContextVars as ``(user_id, "human")``."""
    from framework.observability.usage_context import (
        get_usage_principal_id,
        get_usage_principal_type,
    )

    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            "name": "User Name",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    await auth0_middleware.get_current_user(_request(), _credentials())

    assert get_usage_principal_id() is not None
    assert get_usage_principal_type() == "human"


@pytest.mark.protected_behavior("security-0150")
async def test_auth_service_user_exchange_preserves_authenticated_actor_user_id(monkeypatch, _reset_usage_context):
    from framework.context.tool_context import get_tenant_context
    from framework.observability.usage_context import get_usage_principal_id

    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": canonical_test_user_id("auth0|exchange-token-subject"),
            "actor_user_id": canonical_test_user_id("auth0|originating-user"),
            "actor_provider": "auth0",
            "actor_issuer": "https://tenant.auth0.test/",
            "email": "user@example.com",
            "token_use": "user_exchange",
            "tenant": "tenant-good",
            "scope": "agentflow:conversations",
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    try:
        user = await auth0_middleware.get_current_principal(
            _request(),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
            SecurityScopes(scopes=["agentflow:conversations"]),
        )
        tenant_context = get_tenant_context()
    finally:
        pass

    assert user.identity.subject == canonical_test_user_id("auth0|originating-user")
    assert user.credential_identity.subject == canonical_test_user_id("auth0|exchange-token-subject")
    assert get_usage_principal_id() == user.user_id
    assert tenant_context == ("tenant-good", user.user_id)


@pytest.mark.protected_behavior("security-0220")
async def test_signed_user_exchange_actor_reaches_usage_attribution(monkeypatch, _reset_usage_context):
    from framework.llm import litellm_service
    from framework.observability.usage_context import get_usage_principal_id

    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": "auth0|owner-1",
            "actor_user_id": "auth0|owner-1",
            "actor_provider": "auth0",
            "actor_issuer": "https://example.auth0.com",
            "email": "owner@example.com",
            "name": "Owner Example",
            "token_use": "user_exchange",
            "tenant": "tenant-good",
            "scope": "agentflow:conversations",
            "permissions": ["agentflow:conversations"],
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    actor_identity = PrincipalRef(
        provider="auth0",
        issuer="https://example.auth0.com",
        subject="auth0|owner-1",
        kind="human",
    )
    usage_payloads: list[dict] = []

    async def _no_rate_limit(*_args, **_kwargs) -> None:
        return None

    async def _capture_usage(*, tenant_id: str, model: str, payload: dict, **_kwargs) -> bool:
        assert tenant_id == "tenant-good"
        assert model == "openai/gpt-4o-mini"
        usage_payloads.append(payload)
        return True

    monkeypatch.setattr(litellm_service, "_check_llm_rate_limit_for_user", _no_rate_limit)
    monkeypatch.setattr(usage_recording, "_enqueue_llm_usage_event_payload", _capture_usage)

    principal = await auth0_middleware.get_current_principal(
        _request({"x-agentflow-actor-user-id": "auth0|unsigned-header-attacker"}),
        HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        SecurityScopes(scopes=["agentflow:conversations"]),
    )
    await litellm_service.admit_llm_request("tenant-good")
    execution_charge = ExecutionCharge(
        source="provider_receipt",
        source_reference="auth0-attribution-test-receipt",
        lines=(
            BillableLineItem(
                meter="provider_total",
                quantity=Decimal("1"),
                unit="request",
                unit_size=Decimal("1"),
                unit_price=Decimal("0.01"),
                amount=Decimal("0.01"),
            ),
        ),
        total=Decimal("0.01"),
    )
    recorded = await usage_recording.record_llm_usage_event(
        tenant_id="tenant-good",
        context=None,
        model="openai/gpt-4o-mini",
        input_tokens=10,
        output_tokens=5,
        cached_tokens=0,
        cache_write_tokens=0,
        total_cost_usd=0.01,
        success=True,
        execution_charge=execution_charge,
        installation_id="auth0-attribution-test-installation",
        billing_scope_id="auth0-attribution-test-scope",
        credential_version_id="auth0-attribution-test-credential",
    )

    assert recorded is True
    assert principal.token_use == "user_exchange"
    assert principal.tenant_name == "tenant-good"
    assert principal.credential_identity.subject == "auth0|owner-1"
    assert principal.token_scopes == ("agentflow:conversations",)
    assert principal.delegated_actor is not None
    assert principal.delegated_actor.identity == actor_identity
    assert principal.identity == actor_identity
    assert get_usage_principal_id() == actor_identity.user_id
    assert len(usage_payloads) == 1
    assert usage_payloads[0]["user_id"] == actor_identity.user_id
    assert usage_payloads[0]["principal_type"] == "human"


@pytest.mark.protected_behavior("security-0153")
async def test_delegated_user_exchange_requires_an_explicit_matching_endpoint_scope(monkeypatch):
    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": "agentflow_backend",
            "actor_user_id": "auth0|owner-1",
            "actor_provider": "auth0",
            "actor_issuer": "https://example.auth0.com",
            "token_use": "UsEr_ExChAnGe",
            "tenant": "tenant-good",
            "scope": "agentflow:conversations",
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    credentials = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)

    with pytest.raises(HTTPException) as unscoped_exc:
        await auth0_middleware.get_current_principal(_request(), credentials)
    assert unscoped_exc.value.status_code == 403

    with pytest.raises(HTTPException) as wrong_scope_exc:
        await auth0_middleware.get_current_principal(
            _request(),
            credentials,
            SecurityScopes(scopes=["agentflow:agent:chat"]),
        )
    assert wrong_scope_exc.value.status_code == 403

    principal = await auth0_middleware.get_current_principal(
        _request(),
        credentials,
        SecurityScopes(scopes=["agentflow:conversations"]),
    )
    assert principal.identity.subject == "auth0|owner-1"
    assert principal.token_use == "user_exchange"


@pytest.mark.parametrize("can_cancel", [False, True])
async def test_cancellation_route_accepts_only_the_scoped_signed_automation_owner(
    monkeypatch, _reset_usage_context, can_cancel
):
    from app.endpoints import cancellation

    issuer, audience = "https://tenant.auth0.test/", "https://agentflow-runtime.test"
    monkeypatch.setattr(auth0_middleware.settings, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", f"{issuer}|{audience}")
    monkeypatch.setattr(auth0_middleware, "_jwks_clients", {})
    prefix = auth0_middleware.AUTH0_KEY_PREFIX
    token, jwks = _auth_service_token(
        {
            "sub": "automation-api@clients",
            "gty": "client-credentials",
            "scope": "agentflow:delegate agentflow:agent:chat" + (" agentflow:cancellations" if can_cancel else ""),
            prefix + "tenant": "tenant-good",
            prefix + "actor_user_id": "auth0|automation-owner",
            prefix + "actor_issuer": issuer,
            prefix + "actor_provider": "auth0",
        },
        issuer=issuer,
        audience=audience,
    )
    _install_auth_service_jwks(monkeypatch, jwks)
    cancel_calls = AsyncMock(return_value=[])
    monkeypatch.setattr(cancellation, "cancel_all_calls", cancel_calls)
    monkeypatch.setattr(
        cancellation, "get_database", AsyncMock(side_effect=AssertionError("Empty cancellation must not acquire a DB"))
    )
    application = FastAPI()
    application.include_router(cancellation.router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        response = await client.post("/api/v1/cancel/all", headers={"Authorization": f"Bearer {token}"})
    if not can_cancel:
        assert response.status_code == 403
        cancel_calls.assert_not_awaited()
        return
    assert response.status_code == 200, response.text
    assert response.json()["count"] == 0
    owner = PrincipalRef(provider="auth0", issuer=issuer, subject="auth0|automation-owner", kind="human")
    cancel_calls.assert_awaited_once_with(tenant="tenant-good", user_id=owner.user_id)


@pytest.mark.protected_behavior("security-0151")
async def test_auth_service_user_exchange_without_actor_uses_authenticated_subject(monkeypatch, _reset_usage_context):
    from framework.context.tool_context import get_tenant_context
    from framework.observability.usage_context import get_usage_principal_id

    claims = {
        "iss": "https://auth.example.com/",
        "sub": canonical_test_user_id("auth0|authenticated-user"),
        "token_use": "user_exchange",
        "tenant": "tenant-good",
    }
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    try:
        principal = await auth0_middleware._build_auth_service_principal(
            claims,
            allow_machine=False,
        )
        tenant_context = get_tenant_context()
    finally:
        pass

    assert principal.identity.subject == canonical_test_user_id("auth0|authenticated-user")
    assert principal.credential_identity.subject == canonical_test_user_id("auth0|authenticated-user")
    assert get_usage_principal_id() == principal.user_id
    assert tenant_context == ("tenant-good", principal.user_id)


@pytest.mark.protected_behavior("security-0148")
async def test_auth_service_machine_uses_authenticated_service_subject(monkeypatch, _reset_usage_context):
    from framework.context.tool_context import get_tenant_context
    from framework.observability.usage_context import get_usage_principal_id

    _configure_auth_service(monkeypatch)
    token, jwks = _auth_service_token(
        {
            "sub": "contoso-api@clients",
            "token_use": "client_credentials",
            "tenant": "tenant-good",
        }
    )
    _install_auth_service_jwks(monkeypatch, jwks)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    try:
        principal = await auth0_middleware.get_current_principal(
            _request(),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=token),
        )
        tenant_context = get_tenant_context()
    finally:
        pass

    assert principal.identity.subject == "contoso-api@clients"
    assert principal.credential_identity.subject == "contoso-api@clients"
    assert get_usage_principal_id() == principal.user_id
    assert tenant_context == ("tenant-good", principal.user_id)


@pytest.mark.protected_behavior("security-0147")
async def test_auth_service_machine_rejects_actor_user_id_claim():
    claims = {
        "iss": "https://auth.example.com/",
        "sub": "contoso-api@clients",
        "actor_user_id": canonical_test_user_id("auth0|untrusted-human-override"),
        "token_use": "client_credentials",
        "tenant": "tenant-good",
    }

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._build_auth_service_principal(
            claims,
            allow_machine=True,
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Auth-service machine tokens must not include actor_user_id."


@pytest.mark.protected_behavior("security-0219")
async def test_runtime_session_uses_signed_canonical_user_id(monkeypatch, _reset_usage_context):
    from framework.context.tool_context import get_tenant_context
    from framework.observability.usage_context import get_usage_principal_id

    async def fake_verify_runtime_session_token(_token: str, *, unverified_claims: dict | None = None) -> dict:
        return {
            "iss": "agentflow://runtime",
            "sub": "runtime-provider|credential-subject",
            "user_id": PrincipalRef(
                provider="oidc",
                issuer="https://login.example.com/",
                subject="oidc|originating-user",
                kind="human",
            ).user_id,
            auth0_middleware.AUTH0_CLAIM_KEY: {"user_id": "external-product-row"},
            "email": "runtime@example.com",
            "tenant": "tenant-good",
            "principal_type": "user",
            "principal_provider": "oidc",
            "principal_issuer": "https://login.example.com/",
            "principal_subject": "oidc|originating-user",
            **_runtime_snapshot_claims(provider="oidc"),
        }

    monkeypatch.setattr(auth0_middleware, "_verify_runtime_session_token", fake_verify_runtime_session_token)
    monkeypatch.setattr(auth0_middleware, "_matches_configured_runtime_session_issuer", lambda _claims: True)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    _install_runtime_snapshot(
        monkeypatch,
        {
            "provider": "oidc",
            "principal": {
                "userId": "external-runtime-profile-row",
                "email": "runtime@example.com",
                "displayName": "Runtime User",
            },
            "scopePath": [],
            "effectiveConfig": {},
        },
    )

    try:
        user = await auth0_middleware.get_current_user(_request(), _credentials())
        tenant_context = get_tenant_context()
    finally:
        pass

    assert user.identity.subject == "oidc|originating-user"
    assert user.credential_identity.subject == "oidc|originating-user"
    assert user.name == "Runtime User"
    assert get_usage_principal_id() == user.user_id
    assert tenant_context == ("tenant-good", user.user_id)


@pytest.mark.protected_behavior("security-0212")
async def test_runtime_session_does_not_use_email_as_missing_name(monkeypatch, _reset_usage_context):
    async def fake_verify_runtime_session_token(_token: str, *, unverified_claims: dict | None = None) -> dict:
        return {
            "iss": "agentflow://runtime",
            "sub": "runtime-provider|credential-subject",
            "user_id": PrincipalRef(
                provider="oidc",
                issuer="https://login.example.com/",
                subject="oidc|originating-user",
                kind="human",
            ).user_id,
            "email": "runtime@example.com",
            "tenant": "tenant-good",
            "principal_type": "user",
            "principal_provider": "oidc",
            "principal_issuer": "https://login.example.com/",
            "principal_subject": "oidc|originating-user",
            **_runtime_snapshot_claims(provider="oidc"),
        }

    monkeypatch.setattr(auth0_middleware, "_verify_runtime_session_token", fake_verify_runtime_session_token)
    monkeypatch.setattr(auth0_middleware, "_matches_configured_runtime_session_issuer", lambda _claims: True)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    # The token is opaque: identity travels in the session snapshot.
    _install_runtime_snapshot(
        monkeypatch,
        {
            "provider": "oidc",
            "principal": {"email": "runtime@example.com"},
            "scopePath": [],
            "effectiveConfig": {},
        },
    )

    user = await auth0_middleware.get_current_user(_request(), _credentials())

    assert user.email == "runtime@example.com"
    assert user.name is None


@pytest.mark.protected_behavior("security-0211")
async def test_runtime_machine_session_uses_authenticated_service_subject(
    monkeypatch,
    _reset_usage_context,
):
    from framework.context.tool_context import get_tenant_context
    from framework.observability.usage_context import get_usage_principal_id

    claims = {
        "iss": "agentflow://runtime",
        "sub": "runtime-service|credential-subject",
        "tenant": "tenant-good",
        "principal_type": "service",
        "principal_provider": "runtime-provider",
        "principal_issuer": "https://runtime.example.com/",
        "principal_subject": "runtime-service|credential-subject",
        "user_id": PrincipalRef(
            provider="runtime-provider",
            issuer="https://runtime.example.com/",
            subject="runtime-service|credential-subject",
            kind="service",
        ).user_id,
        **_runtime_snapshot_claims(provider="runtime-provider"),
    }
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    _install_runtime_snapshot(
        monkeypatch,
        {"provider": "runtime-provider", "scopePath": [], "effectiveConfig": {}},
        scoped=True,
    )

    try:
        principal = await auth0_middleware._build_runtime_session_principal(claims)
        tenant_context = get_tenant_context()
    finally:
        pass

    assert principal.identity.subject == "runtime-service|credential-subject"
    assert principal.credential_identity.subject == "runtime-service|credential-subject"
    assert principal.runtime_budget_context == tenant_budget_context("tenant-good")
    assert get_usage_principal_id() == principal.user_id
    assert tenant_context == ("tenant-good", principal.user_id)


def _opaque_runtime_claims() -> dict[str, object]:
    identity = PrincipalRef(
        provider="runtime-provider",
        issuer="https://runtime.example.com/",
        subject="runtime-service|credential-subject",
        kind="service",
    )
    return {
        "iss": "agentflow://runtime",
        "sub": identity.subject,
        "tenant": "tenant-good",
        "principal_type": "service",
        "principal_provider": identity.provider,
        "principal_issuer": identity.issuer,
        "principal_subject": identity.subject,
        "user_id": identity.user_id,
        **_runtime_snapshot_claims(provider=identity.provider),
    }


@pytest.mark.protected_behavior("security-0214")
async def test_runtime_session_rejects_legacy_embedded_context_without_snapshot(
    monkeypatch,
    _reset_usage_context,
):
    claims = _opaque_runtime_claims()
    for key in ("snapshot_id", "session_family", "generation", "context_digest"):
        claims.pop(key)
    claims["runtime"] = {"provider": "untrusted-embedded-context"}
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._build_runtime_session_principal(claims)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Runtime session is stale or invalid."


@pytest.mark.protected_behavior("security-0217")
async def test_runtime_session_rejects_stale_opaque_snapshot(monkeypatch, _reset_usage_context):
    from framework.execution.runtime_sessions import RuntimeSessionReplayError

    async def stale_snapshot(**_kwargs):
        raise RuntimeSessionReplayError("generation changed")

    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    monkeypatch.setattr(auth0_middleware, "_load_runtime_snapshot", stale_snapshot)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._build_runtime_session_principal(_opaque_runtime_claims())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Runtime session is stale or invalid."


@pytest.mark.protected_behavior("security-0218")
async def test_runtime_session_reports_snapshot_store_outage_as_retryable(monkeypatch, _reset_usage_context):
    async def unavailable_snapshot(**_kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    monkeypatch.setattr(auth0_middleware, "_load_runtime_snapshot", unavailable_snapshot)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._build_runtime_session_principal(_opaque_runtime_claims())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Runtime session verification is temporarily unavailable."


@pytest.mark.protected_behavior("security-0215")
@pytest.mark.parametrize(
    ("payload", "detail"),
    [
        (
            {"provider": "runtime-provider", "scopePath": [], "effectiveConfig": {}},
            "Runtime policy snapshot is missing its budget context.",
        ),
        (
            {
                "provider": "runtime-provider",
                "scopePath": [],
                "effectiveConfig": {},
                "budgetContext": {"provider": "invalid"},
            },
            "Runtime policy snapshot contains an invalid budget context.",
        ),
    ],
)
async def test_runtime_session_rejects_missing_or_invalid_budget_context(
    monkeypatch,
    _reset_usage_context,
    payload: dict[str, object],
    detail: str,
):
    claims = {
        "iss": "agentflow://runtime",
        "sub": "runtime-service|credential-subject",
        "tenant": "tenant-good",
        "principal_type": "service",
        "principal_provider": "runtime-provider",
        "principal_issuer": "https://runtime.example.com/",
        "principal_subject": "runtime-service|credential-subject",
        "user_id": PrincipalRef(
            provider="runtime-provider",
            issuer="https://runtime.example.com/",
            subject="runtime-service|credential-subject",
            kind="service",
        ).user_id,
        **_runtime_snapshot_claims(provider="runtime-provider"),
    }
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    _install_runtime_snapshot(monkeypatch, payload, include_budget_context=False, scoped=True)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._build_runtime_session_principal(claims)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == detail


@pytest.mark.protected_behavior("security-0216")
@pytest.mark.parametrize("invalid_effective_config", [None, [], "invalid"])
async def test_runtime_session_rejects_non_object_effective_config(
    monkeypatch,
    _reset_usage_context,
    invalid_effective_config: object,
):
    claims = {
        "iss": "agentflow://runtime",
        "sub": "runtime-service|credential-subject",
        "tenant": "tenant-good",
        "principal_type": "service",
        "principal_provider": "runtime-provider",
        "principal_issuer": "https://runtime.example.com/",
        "principal_subject": "runtime-service|credential-subject",
        "user_id": PrincipalRef(
            provider="runtime-provider",
            issuer="https://runtime.example.com/",
            subject="runtime-service|credential-subject",
            kind="service",
        ).user_id,
        **_runtime_snapshot_claims(provider="runtime-provider"),
    }
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    _install_runtime_snapshot(
        monkeypatch,
        {"provider": "runtime-provider", "scopePath": [], "effectiveConfig": invalid_effective_config},
        scoped=True,
    )

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._build_runtime_session_principal(claims)

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == ("Invalid runtime session token: effectiveConfig violates the settings contract.")


@pytest.mark.protected_behavior("security-0213")
@pytest.mark.parametrize("invalid_user_id", [None, "", "   ", " oidc|originating-user "])
async def test_runtime_session_rejects_invalid_canonical_user_id(
    monkeypatch,
    _reset_usage_context,
    invalid_user_id: object,
):
    async def fake_verify_runtime_session_token(_token: str, *, unverified_claims: dict | None = None) -> dict:
        claims = {
            "iss": "agentflow://runtime",
            "sub": "runtime-provider|credential-subject",
            "user_id": invalid_user_id,
            "email": "runtime@example.com",
            "tenant": "tenant-good",
            "principal_type": "user",
            "principal_provider": "oidc",
            "principal_issuer": "https://login.example.com/",
            "principal_subject": "oidc|originating-user",
            "runtime": {
                "principal": {
                    "userId": "external-runtime-profile-row",
                    "email": "runtime@example.com",
                    "displayName": "Runtime User",
                }
            },
        }
        return claims

    monkeypatch.setattr(auth0_middleware, "_verify_runtime_session_token", fake_verify_runtime_session_token)
    monkeypatch.setattr(auth0_middleware, "_matches_configured_runtime_session_issuer", lambda _claims: True)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware.get_current_user(_request(), _credentials())

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "Invalid runtime session token: user_id must be a non-empty string without padding."


@pytest.mark.protected_behavior("security-0199")
async def test_machine_token_sets_usage_context_to_service(monkeypatch, _reset_usage_context):
    """A verified M2M token uses its authenticated subject as the service ID."""
    from framework.observability.usage_context import (
        get_usage_principal_id,
        get_usage_principal_type,
    )

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    user = await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good", "snc-userid": "svc-client@clients"}),
        _machine_credentials(),
    )

    assert user.identity.subject == "svc-client@clients"
    assert user.credential_identity.subject == "svc-client@clients"
    assert get_usage_principal_id() == user.user_id
    assert get_usage_principal_type() == "service"


@pytest.mark.protected_behavior("security-0198")
async def test_machine_token_rejects_user_header_that_does_not_match_authenticated_subject(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._get_machine_principal(
            _request({"snc-tenant": "tenant-good", "snc-userid": "fabricated-user-row"}),
            "token",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "snc-userid header must match the authenticated machine subject."


@pytest.mark.protected_behavior("security-0197")
async def test_machine_token_rejects_padded_user_header(monkeypatch):
    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)

    with pytest.raises(HTTPException) as exc_info:
        await auth0_middleware._get_machine_principal(
            _request({"snc-tenant": "tenant-good", "snc-userid": " svc-client@clients "}),
            "token",
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "snc-userid header must be a non-empty string without padding."


@pytest.mark.protected_behavior("security-0183")
async def test_get_current_user_sets_tenant_service_tier(monkeypatch, _reset_service_tier_context):
    from framework.llm.service_tier import get_chat_service_tier
    from framework.services import tenant_config_service

    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    async def fake_get_tenant_service_tier() -> str:
        return "priority"

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    monkeypatch.setattr(tenant_config_service, "get_tenant_service_tier", fake_get_tenant_service_tier)
    monkeypatch.setattr("app.middleware.auth0_middleware.get_tenant_service_tier", fake_get_tenant_service_tier)

    await auth0_middleware.get_current_user(_request(), _credentials())

    assert get_chat_service_tier() == "priority"


@pytest.mark.protected_behavior("security-0194")
async def test_machine_principal_sets_tenant_service_tier(monkeypatch, _reset_service_tier_context):
    from framework.llm.service_tier import get_chat_service_tier
    from framework.services import tenant_config_service

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    async def fake_get_tenant_service_tier() -> str:
        return "flex"

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)
    monkeypatch.setattr(tenant_config_service, "get_tenant_service_tier", fake_get_tenant_service_tier)
    monkeypatch.setattr("app.middleware.auth0_middleware.get_tenant_service_tier", fake_get_tenant_service_tier)

    await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good", "snc-userid": "svc-client@clients"}),
        _machine_credentials(),
    )

    assert get_chat_service_tier() == "flex"


@pytest.mark.protected_behavior("security-0154")
async def test_dev_auth_bypass_sets_usage_context_to_human(monkeypatch, _reset_usage_context):
    """Dev-mode bypass is still a human user — not a background "system" task."""
    from framework.observability.usage_context import (
        get_usage_principal_id,
        get_usage_principal_type,
    )

    expected_dev_user = _principal(user_id=canonical_test_user_id("dev|local-user"), tenant="dev-tenant")

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(
        auth0_middleware,
        "_get_dev_user",
        _async_returning(auth0_middleware._bind_authenticated_principal(expected_dev_user)),
    )
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    await auth0_middleware.get_current_user(_request(), None)

    assert get_usage_principal_id() == expected_dev_user.user_id
    assert get_usage_principal_type() == "human"


@pytest.mark.protected_behavior("security-0209")
def test_principal_ids_do_not_collide_across_issuer_or_kind():
    human_a = PrincipalRef(provider="oidc", issuer="https://issuer-a", subject="same", kind="human")
    human_b = PrincipalRef(provider="oidc", issuer="https://issuer-b", subject="same", kind="human")
    service_a = PrincipalRef(provider="oidc", issuer="https://issuer-a", subject="same", kind="service")

    assert len({human_a.user_id, human_b.user_id, service_a.user_id}) == 3


# ---------------------------------------------------------------------------
# Tool-context tenant binding (adversarial ADV-3 P0).
#
# The framework keeps two independent tenant ContextVars: the DB-routing one
# (``framework.database.connection`` / ``set_current_tenant``) and the
# tool-execution one (``framework.context.tool_context.current_tenant_id`` /
# ``get_tenant_id``). Tenant-scoped reads (``ResultCache.get`` /
# ``clear_conversation``) resolve through the latter and fail closed when it
# is unset. The ``conversations.py`` cached-result GET/DELETE handlers and the
# background workers never call ``set_request_tool_context``, so the auth
# dependency itself must bind the tool-context tenant on every authenticated
# path or artifact/cached-result expansion 404s and conversation deletes
# orphan cached rows. ``set_current_tenant`` is stubbed (DB-routing side) so
# these assert only the tool-context var the cache actually reads.
# ---------------------------------------------------------------------------


@pytest.mark.protected_behavior("security-0221")
async def test_user_token_binds_tool_context_tenant(monkeypatch):
    """A real user token makes ``get_tenant_id()`` return the JWT tenant.

    Without this the conversations cached-result GET endpoints (which only
    resolve the principal, never ``set_request_tool_context``) leave the
    tool-context tenant unset and ``ResultCache`` fails closed → SPA 404.
    """
    from framework.context.tool_context import get_tenant_context, get_tenant_id

    async def fake_verify_user_token(_token: str) -> dict:
        return {
            "sub": canonical_test_user_id("auth0|user-1"),
            "email": "user@example.com",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_user_token", fake_verify_user_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    principal = await auth0_middleware.get_current_user(_request(), _credentials())

    assert get_tenant_id() == "tenant-good"
    # User id is bound too — the tenant binding must not clobber it to None.
    assert get_tenant_context() == ("tenant-good", principal.user_id)


@pytest.mark.protected_behavior("security-0193")
async def test_machine_principal_binds_tool_context_tenant(monkeypatch):
    """A verified M2M principal binds ``get_tenant_id()`` to the token tenant.

    The scheduled background paths a machine principal drives must be able to
    write/serve ``cached_results`` rather than silently skipping the cache.
    """
    from framework.context.tool_context import get_tenant_context, get_tenant_id

    async def fake_verify_machine_token(_token: str) -> dict:
        return {
            "sub": "svc-client@clients",
            "gty": "client-credentials",
            "azp": "svc-client-id",
            f"{auth0_middleware.AUTH0_KEY_PREFIX}tenant": "tenant-good",
        }

    monkeypatch.setattr(auth0_middleware, "_verify_machine_token", fake_verify_machine_token)
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    principal = await auth0_middleware.get_current_principal(
        _request({"snc-tenant": "tenant-good", "snc-userid": "svc-client@clients"}),
        _machine_credentials(),
    )

    assert get_tenant_id() == "tenant-good"
    assert get_tenant_context() == ("tenant-good", principal.user_id)


@pytest.mark.protected_behavior("security-0155")
async def test_dev_bypass_binds_tool_context_tenant(monkeypatch):
    """Dev-bypass routes through ``_apply_tenant_context`` and binds the
    tool-context tenant just like real principals."""
    from framework.context.tool_context import get_tenant_id

    expected_dev_user = _principal(user_id=canonical_test_user_id("dev|local-user"), tenant="dev-tenant")

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", True)
    monkeypatch.setattr(auth0_middleware, "_get_dev_user", _async_returning(expected_dev_user))
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda _: None)

    await auth0_middleware.get_current_user(_request(), None)

    assert get_tenant_id() == "dev-tenant"


@pytest.mark.protected_behavior("security-0141")
async def test_apply_tenant_context_binds_both_tenant_vars(monkeypatch):
    """``_apply_tenant_context`` is the single point that binds *both* the
    DB-routing and tool-context tenant vars, keeping them consistent."""
    from framework.context.tool_context import get_tenant_id

    seen: list[str | None] = []
    monkeypatch.setattr(auth0_middleware, "set_current_tenant", lambda name: seen.append(name))

    returned = auth0_middleware._apply_tenant_context(
        "tenant-good",
        invalid_detail="irrelevant",
    )

    assert returned == "tenant-good"
    assert seen == ["tenant-good"]
    assert get_tenant_id() == "tenant-good"

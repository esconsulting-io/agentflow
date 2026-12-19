"""The configured admin provider owns identity and permissions, without fallback."""

import json
from unittest.mock import AsyncMock

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from app.middleware.auth import (
    claims as auth_claims,
    dependencies as auth_dependencies,
    routing as auth_routing,
    tenant as auth_tenant,
    verifiers as auth_verifiers,
)
import config.settings as settings_module
from framework.plugins.contracts import AuthPrincipal
from framework.plugins.registry import plugin_registry


@pytest.fixture
def configured(monkeypatch):
    principal = AuthPrincipal(
        provider="example",
        issuer="https://identity.example",
        subject="person-1",
        principal_type="admin",
        tenant_name="control",
        scopes=("agentflow:conversations",),
        claims={"scope": "agentflow:admin", "iss": "attacker", "tenant": "attacker"},
    )
    provider = AsyncMock()
    provider.authenticate.return_value = principal
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "example")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", True)
    monkeypatch.setattr(plugin_registry, "get_admin_auth_provider", lambda _name: provider)
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)
    return provider


def request():
    return Request({"type": "http", "headers": []})


@pytest.mark.protected_behavior("security-0134")
async def test_provider_identity_scopes_and_verification_cache(configured):
    req = request()
    assert await auth_dependencies.verified_tenant_from_token(req, "opaque") == "control"
    principal = await auth_dependencies._get_current_user(
        req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
    )
    assert principal.identity.provider == "example"
    assert principal.identity.issuer == "https://identity.example"
    assert principal.identity.subject == "person-1"
    assert principal.tenant_name == "control"
    assert principal.token_scopes == ("agentflow:conversations",)
    configured.authenticate.assert_awaited_once()
    await auth_routing.verify_token_for_request(req, "different")
    assert configured.authenticate.await_count == 2


@pytest.mark.protected_behavior("security-0137")
@pytest.mark.parametrize("result,status", [(None, 401), ("machine", 403), ("missing_tenant", 403)])
async def test_rejection_has_no_legacy_fallback(configured, result, status):
    if result is None:
        configured.authenticate.return_value = None
    else:
        configured.authenticate.return_value = configured.authenticate.return_value.model_copy(
            update={"principal_type": "machine"} if result == "machine" else {"tenant_name": None}
        )
    with pytest.raises(HTTPException) as error:
        await auth_dependencies._get_current_principal(
            request(), HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
        )
    assert error.value.status_code == status


@pytest.mark.protected_behavior("security-0133")
async def test_provider_failure_is_retryable_and_not_cached(configured):
    req = request()
    configured.authenticate.side_effect = RuntimeError("offline")
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            await auth_routing.verify_token_for_request(req, "opaque")
        assert error.value.status_code == 503
    assert configured.authenticate.await_count == 2


@pytest.mark.protected_behavior("security-0132")
async def test_provider_denial_status_is_preserved(configured):
    configured.authenticate.side_effect = HTTPException(403, "Access denied")
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(request(), "opaque")
    assert error.value.status_code == 403


@pytest.mark.protected_behavior("security-0125")
@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("has_control_tenant", [True, False])
async def test_mapping_receives_verified_provider_principal(configured, monkeypatch, depth, has_control_tenant):
    from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef, TenantMapping

    if not has_control_tenant:
        configured.authenticate.return_value = configured.authenticate.return_value.model_copy(
            update={"tenant_name": None}
        )
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "example")
    mapping_provider = AsyncMock()
    mapping_provider.resolve_tenant_mapping.return_value = TenantMapping(
        provider="example",
        tenant_name="product",
        scope={"provider": "example", "scope_type": "product", "scope_id": "one"},
    )
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapping_provider)
    path = tuple(
        ScopeRef(provider="example", scope_type=kind, scope_id=value)
        for kind, value in [("product", "one"), ("hq", "headquarters"), ("account", "child")][:depth]
    )
    # Match the real provider contract: only the product maps to a tenant.
    mapping = mapping_provider.resolve_tenant_mapping.return_value
    mapping_provider.resolve_tenant_mapping.side_effect = lambda **kwargs: (
        mapping if kwargs["scope"] == path[0] else None
    )
    resolver = AsyncMock()
    resolver.resolve_validated_scope_path.return_value = ScopePath(
        segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_id) for ref in path)
    )
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "example")
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _name: resolver)
    req = Request(
        {
            "type": "http",
            "headers": [
                (b"snc-tenant", b"product"),
                (b"x-agentflow-scope-provider", b"example"),
                (b"x-agentflow-scope-type", path[-1].scope_type.encode()),
                (b"x-agentflow-scope-id", path[-1].scope_id.encode()),
                (
                    b"x-agentflow-scope-path",
                    json.dumps(
                        [
                            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id}
                            for ref in path
                        ]
                    ).encode(),
                ),
            ],
        }
    )
    principal = await auth_dependencies._get_current_user(
        req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
    )
    assert principal.tenant_name == "product"
    passed = mapping_provider.resolve_tenant_mapping.call_args.kwargs["principal"]
    assert passed == configured.authenticate.return_value
    resolver.resolve_validated_scope_path.assert_awaited_once_with(principal=passed, path=path)


@pytest.mark.protected_behavior("security-0122")
def test_custom_provider_production_config_does_not_require_auth0(configured, monkeypatch):
    monkeypatch.setattr(settings_module, "production_like_environment", lambda: True)
    monkeypatch.setattr(settings_module.settings, "LOCAL_DEVELOPMENT", False)
    monkeypatch.setattr(settings_module.settings, "ENCRYPTION_KEY", SecretStr("ab" * 32))
    monkeypatch.setattr(settings_module.settings, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", ())
    monkeypatch.setattr(settings_module.settings, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", ())
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", False)
    settings_module._validate_production_security_config()


@pytest.mark.protected_behavior("security-0126")
async def test_missing_provider_fails_closed(configured, monkeypatch):
    from framework.plugins.registry import PluginProviderNotFoundError

    def unavailable(_name):
        raise PluginProviderNotFoundError("missing")

    monkeypatch.setattr(plugin_registry, "get_admin_auth_provider", unavailable)
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(request(), "opaque")
    assert error.value.status_code == 503


@pytest.mark.protected_behavior("security-0138")
async def test_runtime_token_keeps_own_trust_and_scopes(configured, runtime_session_signer):
    token = runtime_session_signer({"sub": "runtime-session", "scope": "agentflow:agent:chat"})
    kind, claims = await auth_routing.verify_token_for_request(request(), token)
    assert kind == "runtime"
    assert auth_claims._extract_token_scopes(claims) == ["agentflow:agent:chat"]
    configured.authenticate.assert_not_awaited()


@pytest.mark.protected_behavior("security-0127")
async def test_old_direct_trust_is_disabled(configured):
    with pytest.raises(HTTPException) as error:
        await auth_verifiers._verify_token_against_trust_entries("old", trust_entries=[], principal_label="user")
    assert error.value.status_code == 401


@pytest.mark.protected_behavior("security-0139")
async def test_selected_tenant_without_scope_headers_is_denied(configured, monkeypatch):
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "example")
    req = Request({"type": "http", "headers": [(b"snc-tenant", b"product")]})
    with pytest.raises(HTTPException) as error:
        await auth_dependencies._get_current_user(
            req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
        )
    assert error.value.status_code == 403


@pytest.mark.protected_behavior("security-0140")
@pytest.mark.parametrize("provider_id", ["default", "example"])
async def test_signed_machine_trust_is_independent_of_admin_provider(monkeypatch, legacy_auth0, provider_id):
    token = legacy_auth0.machine_token({"sub": "service@clients"})
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", provider_id)
    provider = AsyncMock()
    monkeypatch.setattr(plugin_registry, "get_admin_auth_provider", lambda _name: provider)
    verified_request = request()
    kind, claims = await auth_routing.verify_token_for_request(verified_request, token)
    assert kind == "machine"
    assert claims["sub"] == "service@clients"
    provider.authenticate.assert_not_awaited()
    # This is a service credential, never a browser/user principal.
    with pytest.raises(HTTPException) as error:
        await auth_dependencies._get_current_user(
            request(), HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )
    assert error.value.status_code == 403
    # A cached machine credential must not bypass the user endpoint's trust policy.
    monkeypatch.setattr(settings_module.settings, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", "https://users.example/|api")
    for req in (request(), verified_request):
        with pytest.raises(HTTPException) as error:
            await auth_dependencies._get_current_user(
                req, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
            )
        assert error.value.status_code == (403 if provider_id == "example" else 401)
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", False)
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(request(), token)
    assert error.value.status_code == 401
    assert error.value.detail == "Direct legacy machine authentication is disabled."


@pytest.mark.protected_behavior("security-0123")
async def test_default_provider_keeps_signed_user_auth(monkeypatch, legacy_auth0):
    token = legacy_auth0.token({"sub": "person"})
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    provider = AsyncMock()
    monkeypatch.setattr(plugin_registry, "get_admin_auth_provider", lambda _name: provider)
    kind, claims = await auth_routing.verify_token_for_request(request(), token)
    assert kind == "user"
    assert claims["sub"] == "person"
    provider.authenticate.assert_not_awaited()


@pytest.mark.protected_behavior("security-0135")
@pytest.mark.parametrize(
    "exception_name", ["ExpiredSignatureError", "InvalidSignatureError", "InvalidAudienceError", "DecodeError"]
)
async def test_provider_invalid_jwt_is_unauthorized(configured, exception_name):
    import jwt

    configured.authenticate.side_effect = getattr(jwt, exception_name)("invalid test credential")
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(request(), "invalid")
    assert error.value.status_code == 401
    assert error.value.detail == "Invalid or expired admin credentials."


@pytest.mark.protected_behavior("security-0136")
async def test_provider_key_network_failure_remains_retryable(configured):
    import jwt

    configured.authenticate.side_effect = jwt.PyJWKClientConnectionError("offline")
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(request(), "opaque")
    assert error.value.status_code == 503


@pytest.fixture
def mapped_admin(configured, monkeypatch):
    from framework.plugins.contracts import TenantMapping

    configured.authenticate.return_value = configured.authenticate.return_value.model_copy(update={"tenant_name": None})
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "example")
    mapper = AsyncMock()
    mapper.resolve_tenant_mapping.return_value = TenantMapping(
        provider="example",
        tenant_name="product",
        scope={"provider": "example", "scope_type": "product", "scope_id": "one"},
    )
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)
    req = Request(
        {
            "type": "http",
            "headers": [
                (b"snc-tenant", b"product"),
                (b"x-agentflow-scope-provider", b"example"),
                (b"x-agentflow-scope-type", b"product"),
                (b"x-agentflow-scope-id", b"one"),
            ],
        }
    )
    return mapper, req


@pytest.mark.protected_behavior("security-0130")
async def test_optional_tenant_uses_verified_mapping_once(configured, mapped_admin):
    mapper, req = mapped_admin
    assert await auth_dependencies.verified_tenant_from_token(req, "opaque") == "product"
    principal = await auth_dependencies._get_current_user(
        req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
    )
    assert principal.tenant_name == "product"
    assert principal.identity.provider == "example"
    assert principal.token_scopes == ("agentflow:conversations",)
    mapper.resolve_tenant_mapping.assert_awaited_once()
    configured.authenticate.assert_awaited_once()
    assert mapper.resolve_tenant_mapping.call_args.kwargs["principal"] == configured.authenticate.return_value


@pytest.mark.protected_behavior("security-0128")
@pytest.mark.parametrize("failure", ["no_mapping", "wrong_scope", "wrong_provider", "wrong_tenant"])
async def test_optional_tenant_mapping_must_match_requested_scope(configured, mapped_admin, failure):
    mapper, req = mapped_admin
    mapping = mapper.resolve_tenant_mapping.return_value
    if failure == "no_mapping":
        mapper.resolve_tenant_mapping.return_value = None
    elif failure == "wrong_scope":
        mapper.resolve_tenant_mapping.return_value = mapping.model_copy(
            update={"scope": mapping.scope.model_copy(update={"scope_id": "other"})}
        )
    elif failure == "wrong_provider":
        mapper.resolve_tenant_mapping.return_value = mapping.model_copy(update={"provider": "other"})
    else:
        mapper.resolve_tenant_mapping.return_value = mapping.model_copy(update={"tenant_name": "other"})
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(req, "opaque")
    assert error.value.status_code == 403


@pytest.mark.protected_behavior("security-0129")
async def test_optional_tenant_mapping_outage_is_retryable(configured, mapped_admin):
    from framework.plugins.contracts import PluginProviderUnavailableError

    mapper, req = mapped_admin
    mapper.resolve_tenant_mapping.side_effect = PluginProviderUnavailableError("offline")
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(req, "opaque")
    assert error.value.status_code == 503


@pytest.mark.protected_behavior("security-0131")
@pytest.mark.parametrize(
    "provider_id,machine_enabled,missing",
    [
        ("default", True, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES"),
        ("example", True, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES"),
    ],
)
def test_production_still_requires_enabled_legacy_trust(configured, monkeypatch, provider_id, machine_enabled, missing):
    monkeypatch.setattr(settings_module, "production_like_environment", lambda: True)
    monkeypatch.setattr(settings_module.settings, "LOCAL_DEVELOPMENT", False)
    monkeypatch.setenv("ENCRYPTION_KEY", "configured")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", provider_id)
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", machine_enabled)
    monkeypatch.setattr(settings_module.settings, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", ())
    monkeypatch.setattr(settings_module.settings, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", ())
    with pytest.raises(RuntimeError, match=missing):
        settings_module._validate_production_security_config()


@pytest.mark.protected_behavior("security-0124")
@pytest.mark.parametrize(
    "failure",
    [
        "malformed",
        "empty",
        "too_deep",
        "wrong_leaf",
        "mixed_provider",
        "unauthorized",
        "rewritten_path",
        "wrong_tenant",
    ],
)
async def test_descendant_tenant_mapping_rejects_unverified_ancestry(configured, monkeypatch, failure):
    from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef, TenantMapping

    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "example")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "example")
    path = [
        {"provider": "example", "scopeType": "product", "scopeId": "one"},
        {"provider": "example", "scopeType": "hq", "scopeId": "headquarters"},
    ]
    resolver = AsyncMock()
    resolver.resolve_validated_scope_path.return_value = ScopePath(
        segments=tuple(
            ScopeOption(
                ref=ScopeRef(provider=item["provider"], scope_type=item["scopeType"], scope_id=item["scopeId"]),
                display_name=item["scopeId"],
            )
            for item in path
        )
    )
    mapper = AsyncMock()
    mapper.resolve_tenant_mapping.return_value = TenantMapping(
        provider="example",
        tenant_name="other" if failure == "wrong_tenant" else "product",
        scope=resolver.resolve_validated_scope_path.return_value.segments[0].ref,
    )
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _name: resolver)
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)
    if failure == "wrong_leaf":
        path[-1]["scopeId"] = "different-hq"
    elif failure == "mixed_provider":
        path[0]["provider"] = "other"
    elif failure == "empty":
        path = []
    elif failure == "too_deep":
        path = path * 17
    elif failure == "unauthorized":
        resolver.resolve_validated_scope_path.side_effect = ValueError("HQ does not belong to product")
    elif failure == "rewritten_path":
        resolver.resolve_validated_scope_path.return_value = ScopePath(
            segments=(
                ScopeOption(
                    ref=ScopeRef(provider="example", scope_type="product", scope_id="other"), display_name="Other"
                ),
            )
        )
    req = Request(
        {
            "type": "http",
            "headers": [
                (b"snc-tenant", b"product"),
                (b"x-agentflow-scope-provider", b"example"),
                (b"x-agentflow-scope-type", b"hq"),
                (b"x-agentflow-scope-id", b"headquarters"),
                (b"x-agentflow-scope-path", b"not-json" if failure == "malformed" else json.dumps(path).encode()),
            ],
        }
    )
    with pytest.raises(HTTPException) as error:
        await auth_dependencies._get_current_user(
            req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
        )
    assert error.value.status_code == 403
    expected = (
        "Requested tenant override is not authorized for the selected scope."
        if failure == "wrong_tenant"
        else "Selected scope ancestry could not be verified."
        if failure in {"unauthorized", "rewritten_path"}
        else "Selected scope path header is invalid."
    )
    assert error.value.detail == expected
    if failure != "wrong_tenant":
        mapper.resolve_tenant_mapping.assert_not_awaited()


@pytest.mark.parametrize(
    "failure,status",
    [(ConnectionError("tenant database unreachable"), 503), (ValueError("mapping refused"), 403)],
    ids=["outage", "rejection"],
)
async def test_admin_tenant_mapping_outage_is_retryable_and_rejection_is_forbidden(
    configured, mapped_admin, failure, status
):
    mapper, req = mapped_admin
    mapper.resolve_tenant_mapping.side_effect = failure
    with pytest.raises(HTTPException) as error:
        await auth_routing.verify_token_for_request(req, "opaque")
    assert (error.value.status_code, error.value.detail) == (status, "Admin tenant mapping could not be verified.")


def _scoped_override(monkeypatch):
    from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef, TenantMapping

    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_TENANT_MAPPING_PROVIDER", "example")
    monkeypatch.setattr(settings_module.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "example")
    path = [
        {"provider": "example", "scopeType": "product", "scopeId": "one"},
        {"provider": "example", "scopeType": "hq", "scopeId": "headquarters"},
    ]
    refs = tuple(ScopeRef(provider=p["provider"], scope_type=p["scopeType"], scope_id=p["scopeId"]) for p in path)
    resolver = AsyncMock()
    resolver.resolve_validated_scope_path.return_value = ScopePath(
        segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_id) for ref in refs)
    )
    mapper = AsyncMock()
    mapper.resolve_tenant_mapping.return_value = TenantMapping(provider="example", tenant_name="product", scope=refs[0])
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _name: resolver)
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)
    headers = [
        (b"snc-tenant", b"product"),
        (b"x-agentflow-scope-provider", b"example"),
        (b"x-agentflow-scope-type", b"hq"),
        (b"x-agentflow-scope-id", b"headquarters"),
        (b"x-agentflow-scope-path", json.dumps(path).encode()),
    ]
    return resolver, mapper, Request({"type": "http", "headers": headers})


@pytest.mark.parametrize(
    "failure,status",
    [(TimeoutError("scope service timed out"), 503), (ValueError("HQ does not belong to product"), 403)],
    ids=["outage", "rejection"],
)
async def test_scope_ancestry_outage_is_retryable_and_rejection_is_forbidden(configured, monkeypatch, failure, status):
    resolver, mapper, req = _scoped_override(monkeypatch)
    resolver.resolve_validated_scope_path.side_effect = failure
    with pytest.raises(HTTPException) as error:
        await auth_dependencies._get_current_user(
            req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
        )
    assert (error.value.status_code, error.value.detail) == (status, "Selected scope ancestry could not be verified.")
    mapper.resolve_tenant_mapping.assert_not_awaited()


@pytest.mark.parametrize(
    "failure,status",
    [(ConnectionError("tenant database unreachable"), 503), (ValueError("mapping refused"), 403)],
    ids=["outage", "rejection"],
)
async def test_tenant_override_outage_is_retryable_and_rejection_is_forbidden(configured, monkeypatch, failure, status):
    _resolver, mapper, req = _scoped_override(monkeypatch)
    mapper.resolve_tenant_mapping.side_effect = failure
    with pytest.raises(HTTPException) as error:
        await auth_dependencies._get_current_user(
            req, HTTPAuthorizationCredentials(scheme="Bearer", credentials="opaque")
        )
    assert (error.value.status_code, error.value.detail) == (
        status,
        "Requested tenant override could not be verified.",
    )

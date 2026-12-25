"""Correctly signed tokens whose claims cannot identify anyone: refused by every built-in path, never a 500.

An identity or name can be longer than a principal may hold. A JSON string may also hold a lone surrogate
(``"\\ud800"``): ``json.loads`` accepts it, so it survives signature verification, but it has no UTF-8 encoding and
therefore no principal ID. Tokens are really signed and travel the real verification path; only the JWKS fetch is faked.
"""

from __future__ import annotations

from base64 import urlsafe_b64encode
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import hashlib
import json
import traceback

from fastapi.security import HTTPAuthorizationCredentials
import jwt
from pydantic import SecretStr, ValidationError
import pytest
from starlette.requests import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware import rate_limit
from agentflow_core.app.middleware.auth import (
    claims as auth_claims,
    dependencies as auth_dependencies,
    tenant as auth_tenant,
)
from agentflow_core.budget import contributed_context
import agentflow_core.config.settings as config_settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.plugins.budget_context import BudgetGuardrailIdentity
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.signed_tokens import LegacyAuth0Issuer

BROKEN = "x\ud800"
AUDIENCE = "agentflow-api"
OIDC = LegacyAuth0Issuer(issuer="https://idp.example.test/realms/acme", audience=AUDIENCE)
LEGACY = LegacyAuth0Issuer(issuer="https://tenant.auth0.test/", audience=AUDIENCE)
AUTH_SERVICE = LegacyAuth0Issuer(issuer="https://broker.example.test", audience=AUDIENCE)
STATIC_ISSUER = "https://backend.example.test"
STATIC_SECRET = "k" * 32
PREFIX = auth_claims.CLAIM_KEY_PREFIX
TENANT = f"{PREFIX}tenant"

USER = {"sub": "user-1", TENANT: "acme"}
MACHINE = {"sub": "svc-1", "gty": "client-credentials", TENANT: "acme"}
MACHINE_ACTOR = {
    "scope": "agentflow:delegate",
    f"{PREFIX}actor_user_id": "person-1",
    f"{PREFIX}actor_issuer": "https://users.example.test",
    f"{PREFIX}actor_provider": "auth0",
}
BROKER_USER = {"sub": "user-1", "tenant": "acme", "token_use": "user_exchange"}
BROKER_MACHINE = {"sub": "svc-1", "tenant": "acme", "token_use": "client_credentials"}
BROKER_ACTOR = {
    "actor_user_id": "person-1",
    "actor_issuer": "https://users.example.test",
    "actor_provider": "auth0",
}
RUNTIME = {
    "sub": "session-1",
    "tenant": "acme",
    "principal_type": "user",
    "principal_provider": "keycloak",
    "principal_issuer": OIDC.issuer,
    "principal_subject": "user-1",
    "user_id": PrincipalRef(provider="keycloak", issuer=OIDC.issuer, subject="user-1", kind="human").user_id,
}

Sign = Callable[[str, dict], str]


@pytest.fixture
def sign(monkeypatch: pytest.MonkeyPatch, fetched_jwks: list[str], runtime_session_signer) -> Sign:
    """Trust one issuer per built-in verifier and sign claims for the named path."""
    entry = {"issuer": OIDC.issuer, "audiences": [AUDIENCE], "provider": "keycloak"}
    for name, value in {
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_ALGORITHMS": ["RS256"],
        "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": json.dumps([entry]),
        "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": json.dumps([{**entry, "machine_when": "auth0_client_credentials"}]),
        "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE": None,
        "AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE": "agentflow:delegate",
        "AGENTFLOW_AUTH_TENANT_CLAIM": None,
        "AGENTFLOW_AUTH_DEFAULT_TENANT": None,
        "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED": True,
        "AGENTFLOW_ADMIN_AUTH_PROVIDER": "default",
        "AGENTFLOW_MACHINE_AUTH_PROVIDER": "default",
        "AUTH_SERVICE_ISSUER": AUTH_SERVICE.issuer,
        "AUTH_SERVICE_AUDIENCE": AUDIENCE,
        "AUTH_SERVICE_ALGORITHMS": ["RS256"],
        "AGENTFLOW_AUTH_STATIC_ISSUER": STATIC_ISSUER,
        "AGENTFLOW_AUTH_STATIC_AUDIENCES": json.dumps([AUDIENCE]),
        "AGENTFLOW_AUTH_STATIC_ALGORITHM": "HS256",
        "AGENTFLOW_AUTH_STATIC_SECRET": SecretStr(STATIC_SECRET),
    }.items():
        monkeypatch.setattr(config_settings.settings, name, value)
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)

    def signed(path: str, claims: dict) -> str:
        if path.startswith("legacy"):
            trusted = f"{LEGACY.issuer}|{AUDIENCE}"
            for name, value in {
                "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": None,
                "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": None,
                "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": trusted,
                "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": trusted,
            }.items():
                monkeypatch.setattr(config_settings.settings, name, value)
        match path:
            case "oidc-user":
                return OIDC.token({**USER, **claims})
            case "oidc-machine":
                return OIDC.token({**MACHINE, **claims})
            case "legacy-user":
                return LEGACY.token({**USER, **claims})
            case "legacy-machine":
                return LEGACY.token({**MACHINE, **claims})
            case "auth-service-user":
                return AUTH_SERVICE.token({**BROKER_USER, **claims})
            case "auth-service-machine":
                return AUTH_SERVICE.token({**BROKER_MACHINE, **claims})
            case "static-key":
                expiry = datetime.now(timezone.utc) + timedelta(minutes=5)
                registered = {"iss": STATIC_ISSUER, "aud": AUDIENCE, "exp": expiry}
                return jwt.encode({**registered, **USER, **claims}, STATIC_SECRET, algorithm="HS256")
            case "runtime-session":
                return runtime_session_signer({**RUNTIME, **claims})
        raise AssertionError(path)

    return signed


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _request() -> Request:
    return Request({"type": "http", "headers": []})


@pytest.mark.protected_behavior("unencodable-identity-is-refused-on-every-built-in-path")
@pytest.mark.parametrize(
    "path, claims",
    [
        pytest.param(path, claims, id=f"{path}-{'-'.join(claims).replace(PREFIX, '')}-{label}")
        for path, label, claims in [
            ("oidc-user", "broken", {"sub": BROKEN}),
            ("oidc-user", "broken", {"name": BROKEN}),
            ("oidc-user", "broken", {"given_name": BROKEN}),
            ("oidc-user", "broken", {"email": f"{BROKEN}@acme.test"}),
            ("oidc-user", "too-long", {"sub": "s" * 400}),
            ("oidc-user", "too-long", {"name": "n" * 256}),
            ("oidc-machine", "broken", {"sub": BROKEN}),
            ("oidc-machine", "broken", {"azp": BROKEN}),
            ("oidc-machine", "broken", {**MACHINE_ACTOR, f"{PREFIX}actor_user_id": BROKEN}),
            ("oidc-machine", "broken-issuer", {**MACHINE_ACTOR, f"{PREFIX}actor_issuer": BROKEN}),
            ("oidc-machine", "empty-issuer", {**MACHINE_ACTOR, f"{PREFIX}actor_issuer": "/"}),
            ("oidc-machine", "broken-provider", {**MACHINE_ACTOR, f"{PREFIX}actor_provider": BROKEN}),
            ("legacy-user", "broken", {"sub": BROKEN}),
            ("legacy-machine", "broken", {"sub": BROKEN}),
            ("static-key", "broken", {"sub": BROKEN}),
            ("auth-service-user", "broken", {"sub": BROKEN}),
            ("auth-service-user", "broken", {"name": BROKEN}),
            ("auth-service-user", "broken", {"email": f"{BROKEN}@acme.test"}),
            ("auth-service-user", "broken", {**BROKER_ACTOR, "actor_user_id": BROKEN}),
            ("auth-service-user", "empty-issuer", {**BROKER_ACTOR, "actor_issuer": "/"}),
            ("auth-service-machine", "broken", {"sub": BROKEN}),
            ("auth-service-machine", "broken", {"azp": BROKEN}),
            ("runtime-session", "broken", {"principal_subject": BROKEN}),
            ("runtime-session", "empty", {"principal_issuer": "/"}),
        ]
    ],
)
async def test_a_signed_token_whose_identity_cannot_be_used_is_refused(sign, path, claims):
    token = sign(path, claims)

    with pytest.raises(ApiError) as error:
        await auth_dependencies.get_current_principal(_request(), _bearer(token))

    assert (error.value.status_code, error.value.code) == (401, ErrorCode.PRINCIPAL_ID_INVALID)
    # The validation error quotes the claim, so a log that renders the refusal must show the refusal alone.
    assert "".join(traceback.format_exception(error.value)).count("Traceback (most recent call last)") == 1


async def test_an_extension_that_fails_after_the_identity_is_checked_does_not_look_like_a_bad_token(sign, monkeypatch):
    async def contributor(**_context: object) -> BudgetGuardrailIdentity:
        return BudgetGuardrailIdentity.model_validate({})

    monkeypatch.setattr(contributed_context, "get_budget_guardrail_identity_contributor", lambda: contributor)

    with pytest.raises(ValidationError):
        await auth_dependencies.get_current_principal(_request(), _bearer(sign("oidc-user", {})))


async def test_a_machine_with_a_broken_subject_is_refused_as_invalid_even_when_it_sends_its_user_id_header(sign):
    """No header can spell a lone surrogate, so a header mismatch must not hide that the credential is the problem."""
    request = Request({"type": "http", "headers": [(b"x-agentflow-user-id", b"svc-1")]})

    with pytest.raises(ApiError) as error:
        await auth_dependencies.get_current_principal(request, _bearer(sign("oidc-machine", {"sub": BROKEN})))

    assert (error.value.status_code, error.value.code) == (401, ErrorCode.PRINCIPAL_ID_INVALID)


async def test_a_non_ascii_identity_signs_in_with_its_exact_principal_id(sign):
    subject, name = "użytkownik-😀", "Zoë 😀"
    request = _request()
    token = sign("oidc-user", {"sub": subject, "name": name, "email": "zoë@acme.test"})

    await auth_dependencies.verified_tenant_from_token(request, token)
    principal = await auth_dependencies.get_current_principal(request, _bearer(token))

    segments = [urlsafe_b64encode(value.encode()).decode().rstrip("=") for value in ("keycloak", OIDC.issuer, subject)]
    assert principal.user_id == f"afp:v1:human:{':'.join(segments)}"
    assert auth_dependencies.cached_rate_limit_subject(request, token) == principal.user_id
    assert (principal.name, principal.email) == (name, "zoë@acme.test")


@pytest.mark.parametrize(
    "path, claims, bucket, refusal",
    [
        ("oidc-user", {"sub": BROKEN}, "tenant:acme", (401, ErrorCode.PRINCIPAL_ID_INVALID)),
        ("oidc-machine", {"sub": BROKEN}, "tenant:acme", (401, ErrorCode.PRINCIPAL_ID_INVALID)),
        ("auth-service-user", {"sub": BROKEN}, "tenant:acme", (401, ErrorCode.PRINCIPAL_ID_INVALID)),
        ("runtime-session", {"user_id": BROKEN}, "tenant:acme", (401, ErrorCode.RUNTIME_SUBJECT_MISMATCH)),
        ("oidc-user", {TENANT: BROKEN}, "ip:203.0.113.7", (403, ErrorCode.TENANT_MAPPING_INVALID)),
        ("oidc-machine", {TENANT: BROKEN}, "ip:203.0.113.7", (403, ErrorCode.TENANT_IDENTITY_INVALID)),
        ("auth-service-user", {"tenant": BROKEN}, "ip:203.0.113.7", (403, ErrorCode.TENANT_IDENTITY_INVALID)),
        ("runtime-session", {"tenant": BROKEN}, "ip:203.0.113.7", (403, ErrorCode.TENANT_IDENTITY_INVALID)),
        ("oidc-user", {"iss": OIDC.issuer + BROKEN}, "ip:203.0.113.7", (401, ErrorCode.TOKEN_ISSUER_INVALID)),
    ],
    ids=[
        "user-sub",
        "machine-sub",
        "auth-service-sub",
        "runtime-user-id",
        "user-tenant",
        "machine-tenant",
        "auth-service-tenant",
        "runtime-tenant",
        "user-issuer",
    ],
)
async def test_a_broken_claim_passes_the_heavy_route_limiter_and_auth_refuses_it(
    sign, monkeypatch, path, claims, bucket, refusal
):
    """The limiter reads the token before auth does, outside any error handler: it must count the request, not fail."""
    counted: list[str] = []
    refusals: list[tuple[int, str]] = []

    async def redis() -> object:
        return object()

    async def count(_redis, key: str, *, ttl_seconds: int) -> int:
        counted.append(key)
        return 1

    async def endpoint(scope, _receive, _send) -> None:
        with pytest.raises(ApiError) as error:
            await auth_dependencies.get_current_principal(Request(scope), _bearer(token))
        refusals.append((error.value.status_code, error.value.code))

    monkeypatch.setattr(rate_limit, "get_shared_redis", redis)
    monkeypatch.setattr(rate_limit, "increment_window_counter", count)
    from agentflow_core.app.asgi import app

    limiter = rate_limit.HeavyRouteRateLimitMiddleware(endpoint, routes=app.routes, limit_per_minute=10)
    token = sign(path, claims)
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/v1/batches",
        "client": ("203.0.113.7", 12345),
        "headers": [(b"authorization", f"Bearer {token}".encode())],
    }

    await limiter(scope, None, None)

    assert refusals == [refusal]
    assert len(counted) == 1
    assert hashlib.sha256(bucket.encode()).hexdigest() in counted[0]

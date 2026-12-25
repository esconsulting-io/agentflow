"""Machine tokens under a custom AGENTFLOW_MACHINE_AUTH_PROVIDER: which verifier gets a token, and what it must return.

User tokens are RS256-signed and travel the real verification path; only the JWKS fetch is faked. An empty
``fetched_jwks`` therefore proves that no built-in JWKS verifier looked at a token.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import logging

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import jwt
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from agentflow_core.agent_mcp.tokens import mint_access_token
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware.auth import (
    claims as auth_claims,
    dependencies as auth_dependencies,
    routing as auth_routing,
    tenant as auth_tenant,
    verifiers as auth_verifiers,
)
import agentflow_core.config.settings as config_settings
from agentflow_core.config.settings import Settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE, runtime_session_issuers
from agentflow_core.plugins.contracts import AuthPrincipal, PluginProviderUnavailableError, ScopePath
from agentflow_core.plugins.registry import plugin_registry
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.signed_tokens import LegacyAuth0Issuer, signing_jwks

ISSUER = "https://idp.example.test/realms/acme"
AUDIENCE = "agentflow-api"
SIGNER = LegacyAuth0Issuer(issuer=ISSUER, audience=AUDIENCE)
OTHER_SIGNER = LegacyAuth0Issuer(issuer="https://machines.example.test", audience=AUDIENCE)
TENANT_PREFIX = f"{auth_claims.CLAIM_KEY_PREFIX}tenant"
USER_ENTRY = {"issuer": ISSUER, "audiences": [AUDIENCE], "provider": "keycloak"}
TRUSTED = json.dumps([USER_ENTRY])
# Accepts SIGNER.machine_token() while the machine provider is "default".
TRUSTED_M2M = json.dumps([{**USER_ENTRY, "machine_when": "auth0_client_credentials"}])
USER_CLAIMS = {"sub": "user-1", TENANT_PREFIX: "acme"}
OPAQUE = "opaque-machine-token"
MACHINE = AuthPrincipal(
    provider="acme-mtls",
    issuer="https://machines.example.test",
    subject="billing-sync",
    principal_type="machine",
    tenant_name="acme",
    scopes=("agentflow:conversations",),
    claims={"scope": "agentflow:admin", "iss": "https://attacker.test"},
)
ADMIN_USER = MACHINE.model_copy(update={"provider": "acme-sso", "subject": "person-1", "principal_type": "user"})


class Provider:
    """An auth provider that returns or raises ``result`` and records the tokens it verified."""

    def __init__(self, result: object = MACHINE) -> None:
        self.result = result
        self.verified: list[str] = []

    async def authenticate(self, *, token, headers=None, metadata=None):
        self.verified.append(token)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class MatchingProvider(Provider):
    """A provider whose ``supports`` returns or raises ``answer`` and records the claims it was shown."""

    def __init__(self, answer: object, result: object = MACHINE) -> None:
        super().__init__(result)
        self.answer = answer
        self.asked: list[tuple[str, dict | None]] = []

    def supports(self, *, token, unverified_claims):
        self.asked.append((token, None if unverified_claims is None else dict(unverified_claims)))
        if isinstance(self.answer, Exception):
            raise self.answer
        if callable(self.answer):
            return self.answer(unverified_claims)
        return self.answer


Select = Callable[..., None]


@pytest.fixture
def select(monkeypatch: pytest.MonkeyPatch, fetched_jwks: list[str]):
    """Select a machine provider, and optionally an admin provider, next to one trusted user issuer."""
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)
    registered = plugin_registry.snapshot()
    for name, value in {
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": None,
        "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": TRUSTED,
        "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": None,
        "AGENTFLOW_AUTH_TENANT_CLAIM": None,
        "AGENTFLOW_AUTH_DEFAULT_TENANT": None,
        "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE": None,
        "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED": True,
        "AGENTFLOW_ADMIN_AUTH_PROVIDER": "default",
        "AGENTFLOW_MACHINE_AUTH_PROVIDER": "acme-machines",
    }.items():
        monkeypatch.setattr(config_settings.settings, name, value)

    def configure(machine: Provider, *, admin: Provider | None = None) -> None:
        plugin_registry.register_provider("machine_auth", "acme-machines", machine)
        if admin is not None:
            plugin_registry.register_provider("admin_auth", "acme-sso", admin)
            monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "acme-sso")

    yield configure
    plugin_registry.restore(registered)


def _request(headers: dict[str, str] | None = None) -> Request:
    encoded = [(key.encode(), value.encode()) for key, value in (headers or {}).items()]
    return Request({"type": "http", "headers": encoded})


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


async def _refusal(dependency, token: str, request: Request | None = None) -> tuple[int, str]:
    with pytest.raises(ApiError) as error:
        await dependency(request or _request(), _bearer(token))
    return error.value.status_code, error.value.code


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    return "\n".join(f"{record.getMessage()} {record.__dict__}" for record in caplog.records)


# --- results of the selected provider ---------------------------------------------------------------------------------


@pytest.mark.protected_behavior("machine-provider-rate-limit-subject-is-the-principal-id")
@pytest.mark.parametrize("legacy_m2m", [True, False])
async def test_a_custom_machine_provider_signs_in_its_service_and_is_asked_once(select, monkeypatch, legacy_m2m):
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", legacy_m2m)
    provider = Provider()
    select(provider)
    request = _request()

    assert await auth_dependencies.verified_tenant_from_token(request, OPAQUE) == "acme"
    subject = auth_dependencies.cached_rate_limit_subject(request, OPAQUE)
    principal = await auth_dependencies.get_current_principal(request, _bearer(OPAQUE))

    assert principal.identity == principal.credential_identity
    assert principal.identity == PrincipalRef(
        provider="acme-mtls", issuer="https://machines.example.test", subject="billing-sync", kind="service"
    )
    assert subject == principal.user_id
    assert principal.tenant_name == "acme"
    assert principal.token_scopes == ("agentflow:conversations",)
    assert principal.token_claims["iss"] == "https://machines.example.test"
    assert principal.is_machine
    assert provider.verified == [OPAQUE]


@pytest.mark.protected_behavior("machine-provider-refusal-is-final")
@pytest.mark.parametrize(
    "result, refusal",
    [
        (None, (401, ErrorCode.MACHINE_TOKEN_INVALID)),
        (jwt.ExpiredSignatureError("expired"), (401, ErrorCode.MACHINE_TOKEN_INVALID)),
        (RuntimeError("offline"), (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)),
        (PluginProviderUnavailableError("offline"), (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)),
        (MACHINE.model_dump(), (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)),
        (MACHINE.model_copy(update={"principal_type": "user"}), (403, ErrorCode.MACHINE_PRINCIPAL_REQUIRED)),
        (MACHINE.model_copy(update={"principal_type": "admin"}), (403, ErrorCode.MACHINE_PRINCIPAL_REQUIRED)),
        (MACHINE.model_copy(update={"tenant_name": None}), (403, ErrorCode.TOKEN_TENANT_MISSING)),
        (MACHINE.model_copy(update={"tenant_name": "a/b"}), (403, ErrorCode.TENANT_IDENTITY_INVALID)),
        (MACHINE.model_copy(update={"subject": "svc\ud800"}), (401, ErrorCode.PRINCIPAL_ID_INVALID)),
        (MACHINE.model_copy(update={"display_name": "svc\ud800"}), (401, ErrorCode.PRINCIPAL_ID_INVALID)),
        (MACHINE.model_copy(update={"issuer": "/"}), (401, ErrorCode.PRINCIPAL_ID_INVALID)),
        (MACHINE.model_copy(update={"tenant_name": "acme "}), (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)),
    ],
    ids=[
        "none",
        "invalid-token",
        "failure",
        "outage",
        "not-a-principal",
        "user",
        "admin",
        "no-tenant",
        "invalid-tenant",
        "broken-unicode-subject",
        "broken-unicode-name",
        "empty-issuer",
        "unvalidated-copy",
    ],
)
async def test_a_machine_provider_refusal_is_final_and_never_reaches_a_built_in_verifier(
    select, fetched_jwks, monkeypatch, result, refusal
):
    """The token is one the built-in M2M trust would accept, and the default tenant would fill its tenant."""
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS", TRUSTED_M2M)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_DEFAULT_TENANT", "acme")
    provider = Provider(result)
    select(provider)
    token = SIGNER.machine_token({TENANT_PREFIX: "acme"})
    request = _request()

    assert await auth_dependencies.verified_tenant_from_token(request, token) is None
    assert auth_dependencies.cached_rate_limit_subject(request, token) is None
    for dependency in (auth_dependencies.get_current_principal, auth_dependencies.get_current_user):
        assert await _refusal(dependency, token, request) == refusal
    assert provider.verified == [token] * 3
    assert fetched_jwks == []


@pytest.mark.protected_behavior("machine-provider-disables-built-in-m2m-verification")
async def test_the_built_in_machine_verifier_is_off_while_a_custom_machine_provider_is_selected(
    select, fetched_jwks, monkeypatch
):
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS", TRUSTED_M2M)
    select(Provider())
    token = SIGNER.machine_token({TENANT_PREFIX: "acme"})

    with pytest.raises(ApiError) as error:
        await auth_verifiers._verify_machine_token(token)

    assert (error.value.status_code, error.value.code) == (401, ErrorCode.LEGACY_MACHINE_AUTH_DISABLED)
    assert fetched_jwks == []

    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_MACHINE_AUTH_PROVIDER", "default")
    assert (await auth_verifiers._verify_machine_token(token))["sub"] == "svc-client@clients"


async def test_a_status_the_machine_provider_raises_is_kept(select):
    select(Provider(HTTPException(429, "Slow down")))

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_principal(_request(), _bearer(OPAQUE))

    assert error.value.status_code == 429


async def test_a_principal_subclass_is_accepted_without_its_extra_fields(select):
    class AcmePrincipal(AuthPrincipal):
        region: str = "eu"

    AcmePrincipal.model_rebuild(_types_namespace={"ScopePath": ScopePath})
    select(Provider(AcmePrincipal(**MACHINE.model_dump())))

    principal = await auth_dependencies.get_current_principal(_request(), _bearer(OPAQUE))

    assert principal.identity.subject == "billing-sync"


async def test_a_principal_subclass_that_fails_while_it_is_read_is_503(select):
    class BrokenPrincipal(AuthPrincipal):
        def model_dump(self, **_options):
            raise RuntimeError("region lookup failed")

    BrokenPrincipal.model_rebuild(_types_namespace={"ScopePath": ScopePath})
    select(Provider(BrokenPrincipal(**MACHINE.model_dump())))

    refusal = await _refusal(auth_dependencies.get_current_principal, OPAQUE)

    assert refusal == (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)


@pytest.mark.protected_behavior("machine-provider-failure-never-logs-the-token")
async def test_a_failed_verification_logs_the_provider_and_error_type_but_not_the_error_text(select, caplog):
    select(Provider(RuntimeError(f"introspection answered 400 for {OPAQUE}")))

    with caplog.at_level(logging.DEBUG):
        refusal = await _refusal(auth_dependencies.get_current_principal, OPAQUE)

    assert refusal == (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)
    logged = _logged(caplog)
    assert "acme-machines" in logged
    assert "RuntimeError" in logged
    assert "introspection answered" not in logged
    assert OPAQUE not in logged


@pytest.mark.protected_behavior("machine-provider-principal-never-names-an-actor")
@pytest.mark.parametrize("prefix", ["", auth_claims.CLAIM_KEY_PREFIX], ids=["plain", "namespaced"])
@pytest.mark.parametrize("claim", ["actor_user_id", "actor_issuer", "actor_provider"])
async def test_a_machine_provider_principal_whose_claims_name_an_actor_is_refused(select, monkeypatch, prefix, claim):
    monkeypatch.setattr(
        config_settings.settings, "AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE", "agentflow:conversations"
    )
    select(Provider(MACHINE.model_copy(update={"claims": {f"{prefix}{claim}": "person-1"}})))

    assert await _refusal(auth_dependencies.get_current_principal, OPAQUE) == (403, ErrorCode.MACHINE_ACTOR_FORBIDDEN)


@pytest.mark.parametrize("setting", ["AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE", "AUTH0_M2M_REQUIRED_SCOPE"])
async def test_the_required_machine_scope_is_enforced_on_the_scopes_the_provider_returns(select, monkeypatch, setting):
    effective = Settings(_env_file=None, **{setting: "agentflow:call"}).AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE", effective)
    # A scope in the raw claims is not one the provider granted.
    provider = Provider(MACHINE.model_copy(update={"claims": {"scope": "agentflow:call"}}))
    select(provider)

    assert await _refusal(auth_dependencies.get_current_principal, OPAQUE) == (403, ErrorCode.MACHINE_SCOPE_REQUIRED)

    provider.result = MACHINE.model_copy(update={"scopes": ("agentflow:call",)})
    principal = await auth_dependencies.get_current_principal(_request(), _bearer(OPAQUE))
    assert principal.token_scopes == ("agentflow:call",)


@pytest.mark.protected_behavior("machine-provider-principal-is-refused-on-user-routes")
@pytest.mark.parametrize("cached", [False, True], ids=["fresh", "cached-by-the-rate-limiter"])
async def test_a_machine_provider_principal_is_refused_where_a_user_is_required(select, cached):
    select(Provider())
    request = _request()
    if cached:
        assert await auth_dependencies.verified_tenant_from_token(request, OPAQUE) == "acme"

    refusal = await _refusal(auth_dependencies.get_current_user, OPAQUE, request)

    assert refusal == (403, ErrorCode.MACHINE_TOKEN_FORBIDDEN)


@pytest.mark.protected_behavior("machine-provider-identity-headers-must-match")
@pytest.mark.parametrize(
    "headers, code",
    [
        ({"x-agentflow-tenant": "other"}, ErrorCode.MACHINE_TENANT_MISMATCH),
        ({"snc-tenant": "other"}, ErrorCode.MACHINE_TENANT_MISMATCH),
        ({"x-agentflow-tenant": "ACME"}, ErrorCode.MACHINE_TENANT_MISMATCH),
        ({"x-agentflow-user-id": "person-1"}, ErrorCode.MACHINE_SUBJECT_MISMATCH),
        ({"snc-userid": "person-1"}, ErrorCode.MACHINE_SUBJECT_MISMATCH),
        ({"x-agentflow-tenant": "acme", "x-agentflow-user-id": "person-1"}, ErrorCode.MACHINE_SUBJECT_MISMATCH),
    ],
)
async def test_identity_headers_that_differ_from_the_verified_machine_are_refused(select, headers, code):
    select(Provider())

    assert await _refusal(auth_dependencies.get_current_principal, OPAQUE, _request(headers)) == (403, code)


async def test_identity_headers_that_equal_the_verified_machine_are_accepted(select):
    select(Provider())
    request = _request({"x-agentflow-tenant": "acme", "x-agentflow-user-id": "billing-sync"})

    principal = await auth_dependencies.get_current_principal(request, _bearer(OPAQUE))

    assert principal.identity.subject == "billing-sync"
    assert principal.delegated_actor is None


# --- routing: one verifier per token ----------------------------------------------------------------------------------


@pytest.mark.protected_behavior("machine-provider-supports-wins-over-a-trusted-user-issuer")
@pytest.mark.parametrize("result", [MACHINE, None], ids=["accepted", "refused"])
async def test_a_token_supports_claims_from_a_trusted_user_issuer_never_reaches_the_user_verifier(
    select, fetched_jwks, result
):
    """Users and machines share this issuer, and the user verifier would accept the token as a user."""
    provider = MatchingProvider(True, result)
    select(provider)
    token = SIGNER.token(USER_CLAIMS)

    refusal = await _refusal(auth_dependencies.get_current_user, token)

    expected = (401, ErrorCode.MACHINE_TOKEN_INVALID) if result is None else (403, ErrorCode.MACHINE_TOKEN_FORBIDDEN)
    assert refusal == expected
    assert provider.verified == [token]
    assert fetched_jwks == []


@pytest.mark.protected_behavior("machine-provider-client-credentials-tokens-are-always-machines")
@pytest.mark.parametrize("admin", [None, Provider(ADMIN_USER)], ids=["built-in-users", "custom-admin"])
@pytest.mark.parametrize(
    "claims",
    [{"gty": "client-credentials"}, {"gty": ["refresh_token", "client_credentials"]}, {"sub": "svc@clients"}],
    ids=["gty", "gty-list", "sub"],
)
async def test_a_client_credentials_token_goes_to_the_machine_provider_without_asking_supports(
    select, fetched_jwks, admin, claims
):
    provider = MatchingProvider(False)
    select(provider, admin=admin)

    kind, _ = await auth_routing.verify_token_for_request(_request(), SIGNER.token({**USER_CLAIMS, **claims}))

    assert kind == "machine_provider"
    assert provider.asked == []
    assert fetched_jwks == []


@pytest.mark.protected_behavior("machine-and-admin-providers-never-fall-back-to-each-other")
@pytest.mark.parametrize("token", [SIGNER.token(USER_CLAIMS), OPAQUE], ids=["jwt", "opaque"])
@pytest.mark.parametrize("purpose", ["tenant", "user", "principal"])
@pytest.mark.parametrize("supported", [True, False])
@pytest.mark.parametrize("refused", [False, True], ids=["accepted", "refused"])
async def test_supports_alone_picks_between_two_custom_providers(
    select, fetched_jwks, token, purpose, supported, refused
):
    machine = MatchingProvider(supported, None if refused else MACHINE)
    admin = Provider(None if refused else ADMIN_USER)
    select(machine, admin=admin)

    if refused:
        with pytest.raises(ApiError) as error:
            await auth_routing.verify_token_for_request(_request(), token, purpose=purpose)
        assert error.value.status_code == 401
    else:
        kind, _ = await auth_routing.verify_token_for_request(_request(), token, purpose=purpose)
        assert kind == ("machine_provider" if supported else "admin_provider")

    assert [machine.verified, admin.verified] == ([[token], []] if supported else [[], [token]])
    assert fetched_jwks == []


async def test_tokens_supports_declines_go_to_the_built_in_user_verifier(select):
    provider = MatchingProvider(False)
    select(provider)

    principal = await auth_dependencies.get_current_user(_request(), _bearer(SIGNER.token(USER_CLAIMS)))

    assert principal.identity == PrincipalRef(provider="keycloak", issuer=ISSUER, subject="user-1", kind="human")
    assert await _refusal(auth_dependencies.get_current_principal, OPAQUE) == (401, ErrorCode.USER_TOKEN_INVALID)
    assert [claims and claims["sub"] for _token, claims in provider.asked] == ["user-1", None]
    assert provider.verified == []


@pytest.mark.protected_behavior("machine-provider-without-supports-never-gets-trusted-user-issuer-tokens")
@pytest.mark.parametrize(
    "trust",
    [{"AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": TRUSTED}, {"AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": f"{ISSUER}|{AUDIENCE}"}],
    ids=["generic", "deprecated"],
)
@pytest.mark.parametrize("token_issuer", [ISSUER, f"{ISSUER}/"], ids=["equal", "trailing-slash"])
async def test_without_supports_a_trusted_user_issuers_token_stays_a_user(select, monkeypatch, trust, token_issuer):
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", None)
    monkeypatch.setattr(config_settings.settings, "AUTH0_ALGORITHMS", ["RS256"])
    for name, value in trust.items():
        monkeypatch.setattr(config_settings.settings, name, value)
    provider = Provider()
    select(provider)

    token = SIGNER.token({**USER_CLAIMS, "iss": token_issuer})
    principal = await auth_dependencies.get_current_user(_request(), _bearer(token))

    assert principal.identity.kind == "human"
    assert provider.verified == []


@pytest.mark.parametrize(
    "token",
    [OTHER_SIGNER.token(USER_CLAIMS), jwt.encode({"sub": "svc-1"}, "k" * 32), OPAQUE],
    ids=["other-issuer", "no-issuer", "opaque"],
)
async def test_without_supports_a_token_the_user_verifier_could_not_accept_is_a_machine_token(
    select, fetched_jwks, token
):
    provider = Provider()
    select(provider)

    principal = await auth_dependencies.get_current_principal(_request(), _bearer(token))

    assert principal.is_machine
    assert provider.verified == [token]
    assert fetched_jwks == []


def _write_claims(claims) -> bool:
    claims["iss"] = "https://attacker.test"
    return True


@pytest.mark.protected_behavior("machine-provider-undecided-token-reaches-no-verifier")
@pytest.mark.parametrize(
    "answer",
    [ValueError(f"cannot parse {SIGNER.token(USER_CLAIMS)} of user-1"), None, 1, "yes", _write_claims],
    ids=["raises", "none", "int", "str", "writes-the-claims"],
)
async def test_a_token_supports_cannot_decide_is_503_verified_by_nobody_and_not_logged(
    select, fetched_jwks, caplog, answer
):
    machine, admin = MatchingProvider(answer), Provider(ADMIN_USER)
    select(machine, admin=admin)
    token = SIGNER.token(USER_CLAIMS)

    with caplog.at_level(logging.DEBUG):
        refusal = await _refusal(auth_dependencies.get_current_principal, token)

    assert refusal == (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)
    assert machine.verified == admin.verified == fetched_jwks == []
    logged = _logged(caplog)
    assert "acme-machines" in logged
    assert token not in logged
    assert "user-1" not in logged
    assert "cannot parse" not in logged


async def test_unreadable_user_trust_is_503_and_never_falls_through_to_the_machine_provider(select, monkeypatch):
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", "not json")
    provider = Provider()
    select(provider)

    refusal = await _refusal(auth_dependencies.get_current_principal, OTHER_SIGNER.token(USER_CLAIMS))

    assert refusal == (503, ErrorCode.ISSUER_CONFIG_INVALID)
    assert provider.verified == []


async def test_two_custom_providers_without_supports_verify_nothing(select):
    """Startup refuses this pair; a request must not guess either."""
    machine, admin = Provider(), Provider(ADMIN_USER)
    select(machine, admin=admin)

    refusal = await _refusal(auth_dependencies.get_current_principal, OPAQUE)

    assert refusal == (503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE)
    assert machine.verified == admin.verified == []


@pytest.mark.protected_behavior("machine-provider-never-sees-agentflows-own-tokens")
@pytest.mark.parametrize(
    "claims",
    [
        {"iss": runtime_session_issuers()[0], "token_use": RUNTIME_SESSION_TOKEN_USE},
        {"iss": "https://auth.example.test"},
        {"iss": "https://backend.example.test"},
        {"iss": "https://agents.example.test", "mcp_public_id": "a" * 22},
    ],
    ids=["runtime-session", "auth-service", "static-key", "agent-mcp"],
)
@pytest.mark.parametrize("provider_class", [lambda: MatchingProvider(True), Provider], ids=["supports", "plain"])
async def test_agentflows_own_tokens_are_refused_and_never_shown_to_the_provider(
    select, monkeypatch, runtime_session_signer, claims, provider_class
):
    for name, value in {
        "AGENT_MCP_PUBLIC_BASE_URL": "https://agents.example.test/",
        "AUTH_SERVICE_ISSUER": "https://auth.example.test",
        "AUTH_SERVICE_AUDIENCE": AUDIENCE,
        "AUTH_SERVICE_ALGORITHMS": ["RS256"],
        "AGENTFLOW_AUTH_STATIC_ISSUER": "https://backend.example.test",
        "AGENTFLOW_AUTH_STATIC_AUDIENCES": json.dumps([AUDIENCE]),
        "AGENTFLOW_AUTH_STATIC_ALGORITHM": "HS256",
        "AGENTFLOW_AUTH_STATIC_SECRET": SecretStr("7f3a9c1e5b8d2046af13c7e90b64d825"),
    }.items():
        monkeypatch.setattr(config_settings.settings, name, value)
    provider = provider_class()
    select(provider)
    # The client-credentials shape must not pull it out of its own verifier either. Nobody's key signed it.
    kid = signing_jwks()["keys"][0]["kid"]
    forged = jwt.encode({"aud": AUDIENCE, "sub": "svc@clients", **claims}, "x" * 32, headers={"kid": kid})

    status, _code = await _refusal(auth_dependencies.get_current_principal, forged)

    assert status == 401
    assert getattr(provider, "asked", []) == []
    assert provider.verified == []


@pytest.mark.protected_behavior("machine-provider-owns-a-same-origin-service-token")
@pytest.mark.parametrize(
    "service_token",
    [
        LegacyAuth0Issuer(issuer="https://app.example.test", audience=AUDIENCE).token({"sub": "billing-sync"}),
        OTHER_SIGNER.token({"sub": "billing-sync", "mcp_public_id": "a" * 22}),
    ],
    ids=["same-origin", "same-claim"],
)
async def test_only_agent_mcp_access_tokens_skip_supports(select, monkeypatch, service_token):
    """A customer's service can sign tokens on the origin AgentFlow is served from; the issuer alone proves nothing."""
    origin = "https://app.example.test"
    monkeypatch.setattr(config_settings.settings, "AGENT_MCP_PUBLIC_BASE_URL", origin)
    monkeypatch.setattr(config_settings.settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 40))
    machine, admin = MatchingProvider(True), Provider(ADMIN_USER)
    select(machine, admin=admin)
    mcp_token, _ttl = mint_access_token(
        resource=f"{origin}/mcp/agent",
        subject="person-1",
        tenant="acme",
        public_id="a" * 22,
        grant_id="grant-1",
        client_id="client-1",
        scope="mcp",
        email=None,
        name=None,
        permissions=(),
        login_issuer=ISSUER,
    )

    principal = await auth_dependencies.get_current_principal(_request(), _bearer(service_token))
    refusal = await _refusal(auth_dependencies.get_current_user, service_token)
    await auth_dependencies.get_current_principal(_request(), _bearer(mcp_token))

    assert principal.is_machine
    assert refusal == (403, ErrorCode.MACHINE_TOKEN_FORBIDDEN)
    assert set(machine.verified) == {token for token, _claims in machine.asked} == {service_token}
    assert admin.verified == [mcp_token]

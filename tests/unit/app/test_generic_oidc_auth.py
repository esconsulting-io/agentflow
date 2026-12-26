"""Built-in OIDC/JWKS trust from AGENTFLOW_AUTH_* issuer entries, and the legacy AUTH0_* trust it replaces.

Tokens are RS256-signed and travel the real verification path; only the JWKS and discovery fetches are faked.
"""

from __future__ import annotations

from base64 import urlsafe_b64encode
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import subprocess
import sys

from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from jwt.algorithms import RSAAlgorithm
import pytest
from starlette.requests import Request

from agentflow_core.app.middleware.auth import (
    claims as auth_claims,
    dependencies as auth_dependencies,
    principals as auth_principals,
    routing as auth_routing,
    startup as auth_startup,
    tenant as auth_tenant,
    trust as auth_trust,
)
from agentflow_core.config.auth_settings import IssuerOverlap, resolve_claim_names
import agentflow_core.config.settings as config_settings
from agentflow_core.config.settings import Settings
from agentflow_core.security.oidc_discovery import OidcDiscoveryCache
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.signed_tokens import LegacyAuth0Issuer, signing_jwks

ISSUER = "https://idp.example.test/realms/acme"
AUDIENCE = "agentflow-api"
JWKS_URL = "http://keycloak:8080/realms/acme/protocol/openid-connect/certs"
DISCOVERED_JWKS_URL = "http://keycloak:8080/realms/acme/discovered/certs"
SIGNER = LegacyAuth0Issuer(issuer=ISSUER, audience=AUDIENCE)
TENANT_PREFIX = f"{auth_claims.CLAIM_KEY_PREFIX}tenant"


def _entry(**fields) -> dict:
    return {"issuer": ISSUER, "audiences": [AUDIENCE], "provider": "keycloak", **fields}


def _trust(
    monkeypatch: pytest.MonkeyPatch,
    *,
    user: list[dict] | None = None,
    m2m: list[dict] | None = None,
    tenant_claim: list[str] | None = None,
    default_tenant: str | None = None,
) -> None:
    values = {
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": None,
        "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": None if user is None else json.dumps(user),
        "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": None if m2m is None else json.dumps(m2m),
        "AGENTFLOW_AUTH_TENANT_CLAIM": None if tenant_claim is None else json.dumps(tenant_claim),
        "AGENTFLOW_AUTH_DEFAULT_TENANT": default_tenant,
        "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE": None,
        "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED": True,
    }
    for name, value in values.items():
        monkeypatch.setattr(config_settings.settings, name, value)
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)


def _discovery(monkeypatch: pytest.MonkeyPatch, document: object) -> list[str]:
    urls: list[str] = []

    async def fetch(url: str) -> object:
        urls.append(url)
        if isinstance(document, Exception):
            raise document
        return document

    monkeypatch.setattr(
        auth_trust, "oidc_discovery", OidcDiscoveryCache(fetch=fetch, allow_private_network=lambda: True)
    )
    return urls


def _request(headers: dict[str, str] | None = None) -> Request:
    encoded = [(key.lower().encode("latin-1"), value.encode("latin-1")) for key, value in (headers or {}).items()]
    return Request({"type": "http", "headers": encoded})


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


def _b64url(value: bytes) -> bytes:
    return urlsafe_b64encode(value).rstrip(b"=")


def _afp(kind: str, provider: str, issuer: str, subject: str) -> str:
    """The afp:v1 principal ID, spelled out independently of PrincipalRef."""

    def segment(value: str) -> str:
        return urlsafe_b64encode(value.encode()).decode().rstrip("=")

    return f"afp:v1:{kind}:{segment(provider)}:{segment(issuer)}:{segment(subject)}"


# --- key sources ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "fields, key_set_url",
    [({"jwks_url": JWKS_URL}, JWKS_URL), ({}, f"{ISSUER}/.well-known/jwks.json")],
    ids=["jwks_url", "issuer-well-known"],
)
async def test_a_trusted_issuer_user_token_is_verified_and_labelled_with_the_entrys_provider(
    fetched_jwks, monkeypatch, fields, key_set_url
):
    _trust(monkeypatch, user=[_entry(**fields)])

    principal = await auth_dependencies.get_current_user(
        _request(), _bearer(SIGNER.token({"sub": "user-1", TENANT_PREFIX: "tenant-good"}))
    )

    assert principal.identity == PrincipalRef(provider="keycloak", issuer=ISSUER, subject="user-1", kind="human")
    assert principal.tenant_name == "tenant-good"
    assert fetched_jwks == [key_set_url]


async def test_a_discovery_issuer_verifies_with_the_discovered_jwks_uri(fetched_jwks, monkeypatch):
    _trust(monkeypatch, user=[_entry(discovery=True)])
    discovery_urls = _discovery(monkeypatch, {"issuer": ISSUER, "jwks_uri": DISCOVERED_JWKS_URL})

    principal = await auth_dependencies.get_current_user(
        _request(), _bearer(SIGNER.token({"sub": "user-1", TENANT_PREFIX: "tenant-good"}))
    )

    assert principal.identity.provider == "keycloak"
    assert discovery_urls == [f"{ISSUER}/.well-known/openid-configuration"]
    assert fetched_jwks == [DISCOVERED_JWKS_URL]


@pytest.mark.protected_behavior("oidc-discovery-failure-never-falls-back")
@pytest.mark.parametrize(
    "document",
    [ConnectionError("unreachable"), {"issuer": f"{ISSUER}/", "jwks_uri": DISCOVERED_JWKS_URL}],
    ids=["unreachable", "issuer-mismatch"],
)
async def test_a_discovery_failure_is_503_and_never_falls_back_to_another_key_set(fetched_jwks, monkeypatch, document):
    _trust(monkeypatch, user=[_entry(discovery=True)])
    _discovery(monkeypatch, document)

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(
            _request(), _bearer(SIGNER.token({"sub": "user-1", TENANT_PREFIX: "tenant-good"}))
        )

    assert error.value.status_code == 503
    assert fetched_jwks == []


async def test_a_token_from_an_issuer_outside_the_trusted_list_is_refused(fetched_jwks, monkeypatch):
    _trust(monkeypatch, user=[_entry()])
    other = LegacyAuth0Issuer(issuer="https://other.example.test", audience=AUDIENCE)

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(_request(), _bearer(other.token({"sub": "user-1"})))

    assert error.value.status_code == 401
    assert fetched_jwks == []


@pytest.mark.protected_behavior("oidc-trust-refuses-hmac-over-the-public-key")
async def test_an_hs256_token_is_refused_even_when_signed_with_the_public_key(fetched_jwks, monkeypatch):
    """Algorithm confusion: an HMAC over the issuer's public key must not verify."""
    _trust(monkeypatch, user=[_entry(jwks_url=JWKS_URL)])
    jwk = signing_jwks()["keys"][0]
    public_pem = RSAAlgorithm.from_jwk(jwk).public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    now = int(datetime.now(timezone.utc).timestamp())
    payload = {"iss": ISSUER, "aud": AUDIENCE, "sub": "user-1", TENANT_PREFIX: "tenant-good", "exp": now + 300}
    signing_input = b".".join(
        _b64url(json.dumps(part).encode()) for part in ({"alg": "HS256", "typ": "JWT", "kid": jwk["kid"]}, payload)
    )
    token = b".".join([signing_input, _b64url(hmac.new(public_pem, signing_input, hashlib.sha256).digest())])

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(_request(), _bearer(token.decode()))

    assert error.value.status_code == 401


# --- tenants ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "global_claim, entry_claim, claims",
    [
        (["tenant"], None, {"tenant": "tenant-good"}),
        (["agentflow", "tenant"], None, {"agentflow": {"tenant": "tenant-good"}}),
        (None, ["https://example.test/claims", "tenant"], {"https://example.test/claims": {"tenant": "tenant-good"}}),
        (["tenant"], ["org", "tenant"], {"tenant": "tenant-other", "org": {"tenant": "tenant-good"}}),
    ],
    ids=["flat", "nested", "entry-namespaced-key", "entry-overrides-global"],
)
async def test_the_tenant_is_read_at_the_configured_literal_claim_path(
    fetched_jwks, monkeypatch, global_claim, entry_claim, claims
):
    fields = {} if entry_claim is None else {"tenant_claim": entry_claim}
    _trust(monkeypatch, user=[_entry(**fields)], tenant_claim=global_claim)

    principal = await auth_dependencies.get_current_user(_request(), _bearer(SIGNER.token({"sub": "u", **claims})))

    assert principal.tenant_name == "tenant-good"


async def test_a_configured_tenant_claim_path_replaces_the_namespaced_tenant_lookup(fetched_jwks, monkeypatch):
    _trust(monkeypatch, user=[_entry()], tenant_claim=["tenant"])

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(
            _request(), _bearer(SIGNER.token({"sub": "u", TENANT_PREFIX: "tenant-good"}))
        )

    assert error.value.status_code == 403
    assert error.value.detail == "User account is not associated with a tenant. Contact your administrator."


async def test_a_non_string_tenant_at_the_claim_path_is_refused(fetched_jwks, monkeypatch):
    _trust(monkeypatch, user=[_entry()], tenant_claim=["tenant"])

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(_request(), _bearer(SIGNER.token({"sub": "u", "tenant": ["a"]})))

    assert error.value.status_code == 403
    assert error.value.detail == "Token tenant claim is not a tenant name."


@pytest.mark.parametrize(
    "claims", [{}, {"tenant": "tenant-good"}, {"tenant": "Tenant-Good"}], ids=["absent", "equal", "same-canonical"]
)
async def test_the_default_tenant_fills_a_missing_tenant_and_accepts_an_equal_one(fetched_jwks, monkeypatch, claims):
    _trust(monkeypatch, user=[_entry()], tenant_claim=["tenant"], default_tenant="tenant-good")

    principal = await auth_dependencies.get_current_user(_request(), _bearer(SIGNER.token({"sub": "u", **claims})))

    assert principal.tenant_name == "tenant-good"


@pytest.mark.protected_behavior("auth-default-tenant-refuses-another-token-tenant")
@pytest.mark.parametrize(
    "tenant_claim, claims",
    [
        (["tenant"], {"tenant": "tenant-other"}),
        (None, {TENANT_PREFIX: "tenant-other"}),
        (None, {TENANT_PREFIX: ""}),
        (None, {TENANT_PREFIX: 5}),
    ],
    ids=["claim-path", "namespaced-claim", "empty-namespaced-claim", "non-string-namespaced-claim"],
)
async def test_a_token_tenant_that_differs_from_the_default_tenant_is_refused(
    fetched_jwks, monkeypatch, tenant_claim, claims
):
    _trust(monkeypatch, user=[_entry()], tenant_claim=tenant_claim, default_tenant="tenant-good")
    token = SIGNER.token({"sub": "u", **claims})

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(_request(), _bearer(token))

    assert error.value.status_code == 403
    assert error.value.detail == "Token tenant does not match the configured default tenant."
    assert await auth_dependencies.verified_tenant_from_token(_request(), token) is None


@pytest.mark.parametrize(
    "claims",
    [{TENANT_PREFIX: "tenant-other"}, {TENANT_PREFIX: ""}, {"tenant": ""}, {"tenant": 5}, {TENANT_PREFIX: "  "}],
    ids=["other-tenant", "empty-namespaced", "empty-plain", "non-string-plain", "blank-namespaced"],
)
async def test_a_machine_token_tenant_other_than_the_default_tenant_is_refused(fetched_jwks, monkeypatch, claims):
    _trust(monkeypatch, m2m=[_entry()], default_tenant="tenant-good")
    token = SIGNER.token({"sub": "svc-1", **claims})

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_principal(_request(), _bearer(token))

    assert error.value.status_code == 403
    assert error.value.detail == "Token tenant does not match the configured default tenant."
    assert await auth_dependencies.verified_tenant_from_token(_request(), token) is None


@pytest.mark.parametrize("claims", [{}, {"tenant": "tenant-good"}], ids=["absent", "equal"])
async def test_the_default_tenant_applies_to_machine_tokens_and_the_pre_auth_lookup(fetched_jwks, monkeypatch, claims):
    _trust(monkeypatch, m2m=[_entry()], default_tenant="tenant-good")
    token = SIGNER.token({"sub": "svc-1", **claims})

    principal = await auth_dependencies.get_current_principal(_request(), _bearer(token))

    assert principal.tenant_name == "tenant-good"
    assert await auth_dependencies.verified_tenant_from_token(_request(), token) == "tenant-good"


@pytest.mark.parametrize(
    "tenant_claim", [None, ["tenant"], ["agentflow", "tenant"], ["org", "agentflow", "tenant"]], ids=repr
)
async def test_an_agent_mcp_users_tenant_is_placed_where_the_configured_claim_path_reads_it(monkeypatch, tenant_claim):
    _trust(monkeypatch, user=[_entry()], tenant_claim=tenant_claim)
    claims = {"iss": ISSUER, "sub": "user-1", "org": {"plan": "pro"}}

    auth_claims.place_tenant_claim(claims, "tenant-good", auth_claims.tenant_claim_path(None))
    principal = await auth_principals.build_user_principal(claims, raw_token="")

    assert principal.tenant_name == "tenant-good"
    assert claims["org"]["plan"] == "pro"


# --- machine credentials ----------------------------------------------------------------------------------------------

_SHARED_ISSUER_TRUST = {
    "user": [_entry(jwks_url=JWKS_URL)],
    "m2m": [_entry(jwks_url=JWKS_URL, machine_when={"claim": "azp_type", "in": ["service"]})],
    "tenant_claim": ["tenant"],
}


async def test_machine_when_routes_an_issuers_service_tokens_to_the_machine_verifier(fetched_jwks, monkeypatch):
    _trust(monkeypatch, **_SHARED_ISSUER_TRUST)
    machine_token = SIGNER.token({"sub": "svc-1", "azp_type": "service", "tenant": "tenant-good"})
    user_token = SIGNER.token({"sub": "user-1", "tenant": "tenant-good"})

    machine_kind, _ = await auth_routing.verify_token_for_request(_request(), machine_token)
    user_kind, _ = await auth_routing.verify_token_for_request(_request(), user_token)
    principal = await auth_dependencies.get_current_principal(_request(), _bearer(machine_token))

    assert (machine_kind, user_kind) == ("machine", "user")
    assert principal.credential_identity == PrincipalRef(
        provider="keycloak", issuer=ISSUER, subject="svc-1", kind="service"
    )
    assert principal.tenant_name == "tenant-good"


async def test_a_machine_token_is_refused_on_a_user_only_endpoint(fetched_jwks, monkeypatch):
    _trust(monkeypatch, **_SHARED_ISSUER_TRUST)
    machine_token = SIGNER.token({"sub": "svc-1", "azp_type": "service", "tenant": "tenant-good"})

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(_request(), _bearer(machine_token))

    assert error.value.status_code == 403


@pytest.mark.parametrize("grant_type", ["client-credentials", ["client-credentials"]], ids=["string", "list"])
async def test_a_client_credentials_token_from_a_user_issuer_is_never_a_user(fetched_jwks, monkeypatch, grant_type):
    _trust(monkeypatch, user=[_entry()], tenant_claim=["tenant"])
    token = SIGNER.token({"sub": "svc-1", "gty": grant_type, "tenant": "tenant-good"})

    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_user(_request(), _bearer(token))

    assert error.value.status_code == 403
    assert error.value.detail == "Bearer token is a client-credentials machine token."


async def test_every_token_from_an_m2m_only_issuer_is_a_machine_credential(fetched_jwks, monkeypatch):
    _trust(monkeypatch, m2m=[_entry()], tenant_claim=["tenant"])
    token = SIGNER.token({"sub": "svc-1", "tenant": "tenant-good"})

    principal = await auth_dependencies.get_current_principal(_request(), _bearer(token))

    assert principal.credential_identity == PrincipalRef(
        provider="keycloak", issuer=ISSUER, subject="svc-1", kind="service"
    )


# --- principal IDs ----------------------------------------------------------------------------------------------------


async def test_the_rate_limit_subject_is_the_downstream_principal_id_for_a_generic_provider(fetched_jwks, monkeypatch):
    _trust(monkeypatch, user=[_entry()])
    token = SIGNER.token({"sub": "user-1", TENANT_PREFIX: "tenant-good"})
    request = _request()

    assert await auth_dependencies.verified_tenant_from_token(request, token) == "tenant-good"
    subject = auth_dependencies.cached_rate_limit_subject(request, token)
    principal = await auth_dependencies.get_current_user(request, _bearer(token))

    assert subject == principal.identity.user_id == _afp("human", "keycloak", ISSUER, "user-1")


@pytest.mark.protected_behavior("auth-legacy-auth0-principal-ids-unchanged")
async def test_legacy_auth0_trust_keeps_the_exact_afp_v1_principal_ids(legacy_auth0, monkeypatch):
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)
    user_token = legacy_auth0.token({"sub": "auth0|user-1", TENANT_PREFIX: "tenant-good"})
    machine_token = legacy_auth0.machine_token({TENANT_PREFIX: "tenant-good"})
    request = _request()

    await auth_dependencies.verified_tenant_from_token(request, user_token)
    rate_limit_subject = auth_dependencies.cached_rate_limit_subject(request, user_token)
    user = await auth_dependencies.get_current_user(request, _bearer(user_token))
    machine = await auth_dependencies.get_current_principal(_request(), _bearer(machine_token))

    expected_user = (
        "afp:v1:human:YXV0aDA:aHR0cHM6Ly90ZW5hbnQuYXV0aDAudGVzdA:YXV0aDB8dXNlci0x"  # auth0, issuer, auth0|user-1
    )
    assert user.identity.user_id == rate_limit_subject == expected_user
    assert machine.credential_identity.user_id == (
        "afp:v1:service:YXV0aDA:aHR0cHM6Ly90ZW5hbnQuYXV0aDAudGVzdA:c3ZjLWNsaWVudEBjbGllbnRz"  # svc-client@clients
    )


async def test_a_generic_entry_labelled_auth0_keeps_a_migrated_auth0_users_principal_id(fetched_jwks, monkeypatch):
    legacy = LegacyAuth0Issuer()
    _trust(monkeypatch, user=[{"issuer": legacy.issuer, "audiences": [legacy.audience], "provider": "auth0"}])

    principal = await auth_dependencies.get_current_user(
        _request(), _bearer(legacy.token({"sub": "auth0|user-1", TENANT_PREFIX: "tenant-good"}))
    )

    assert principal.identity.user_id == "afp:v1:human:YXV0aDA:aHR0cHM6Ly90ZW5hbnQuYXV0aDAudGVzdA:YXV0aDB8dXNlci0x"


# --- startup reporting ------------------------------------------------------------------------------------------------


def _warnings(caplog: pytest.LogCaptureFixture, event: str) -> list[object]:
    return [record.data for record in caplog.records if getattr(record, "event", None) == event]


def test_startup_warns_once_listing_every_deprecated_auth_setting_in_use(monkeypatch, caplog):
    deprecated = Settings(_env_file=None, AUTH0_DOMAIN="tenant.auth0.test", AUTH0_M2M_REQUIRED_SCOPE="svc")
    claim_names = resolve_claim_names(
        dict.fromkeys(("AGENTFLOW_AUTH_CLAIM_NAMESPACE", "AUTH0_CLAIM_NAMESPACE", "AGENTFLOW_AUTH_CLAIM_KEY"))
        | {"AUTH0_CLAIM_KEY": "agentflow"}
        | dict.fromkeys(
            (
                "AGENTFLOW_AUTH_FALLBACK_CLAIM_KEY",
                "AUTH0_LEGACY_CLAIM_KEY",
                "AGENTFLOW_AUTH_FALLBACK_CLAIM_NAMESPACES",
                "AUTH0_LEGACY_CLAIM_NAMESPACES",
            )
        )
    )
    monkeypatch.setattr(auth_startup, "settings", deprecated)
    monkeypatch.setattr(auth_startup, "AUTH_CLAIM_NAMES", claim_names)
    monkeypatch.setattr(auth_startup, "AUTH_ISSUER_OVERLAP_WARNINGS", ())

    with caplog.at_level(logging.WARNING):
        auth_startup.report_auth_configuration()

    assert _warnings(caplog, "auth.config.deprecated") == [
        {
            "settings": [
                {"name": "AUTH0_M2M_REQUIRED_SCOPE", "replacement": "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE"},
                {"name": "AUTH0_CLAIM_KEY", "replacement": "AGENTFLOW_AUTH_CLAIM_KEY"},
                {"name": "AUTH0_DOMAIN", "replacement": None},
            ]
        }
    ]


def test_startup_reports_nothing_for_generic_settings_and_warns_per_legacy_issuer_overlap(monkeypatch, caplog):
    overlap = IssuerOverlap(
        setting="AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", other_setting="AUTH_SERVICE_ISSUER", issuer=ISSUER
    )
    monkeypatch.setattr(auth_startup, "settings", Settings(_env_file=None, AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE="svc"))
    monkeypatch.setattr(auth_startup, "AUTH_ISSUER_OVERLAP_WARNINGS", (overlap,))

    with caplog.at_level(logging.WARNING):
        auth_startup.report_auth_configuration()

    assert _warnings(caplog, "auth.config.deprecated") == []
    assert _warnings(caplog, "auth.config.issuer_overlap") == [
        {"setting": "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", "other_setting": "AUTH_SERVICE_ISSUER", "issuer": ISSUER}
    ]


@pytest.mark.parametrize("default_tenant", ["Tenant-Good", "tenant.good"])
def test_startup_refuses_a_default_tenant_that_is_not_a_canonical_tenant_name(monkeypatch, default_tenant):
    configured = Settings(_env_file=None, AGENTFLOW_AUTH_DEFAULT_TENANT=default_tenant)
    monkeypatch.setattr(auth_startup, "settings", configured)

    with pytest.raises(RuntimeError, match="AGENTFLOW_AUTH_DEFAULT_TENANT"):
        auth_startup.report_auth_configuration()


# --- deprecated import path -------------------------------------------------------------------------------------------


def _python(code: str, *flags: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, *flags, "-c", code],
        cwd=Path(__file__).parents[3],
        env={**os.environ, "PYTHON_DOTENV_DISABLED": "1"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_deprecated_auth0_middleware_path_warns_and_keeps_the_extension_names():
    names = "parse_special_keys, get_current_principal, get_current_user, security, AuthenticatedPrincipal"
    code = (
        f"from agentflow_core.app.middleware.auth0_middleware import {names}, AUTH0_KEY_PREFIX, AUTH0_CLAIM_KEY\n"
        "import agentflow_core.app.extension_api as api\n"
        "from agentflow_core.app.middleware.auth.claims import CLAIM_KEY_PREFIX, parse_special_keys as current\n"
        "assert (get_current_principal, get_current_user, security, AuthenticatedPrincipal) == "
        "(api.get_current_principal, api.get_current_user, api.security, api.AuthenticatedPrincipal)\n"
        "assert parse_special_keys is current and AUTH0_KEY_PREFIX == CLAIM_KEY_PREFIX\n"
        "print(AUTH0_CLAIM_KEY)"
    )

    imported = _python(code, "-W", "ignore::DeprecationWarning")
    strict = _python("import agentflow_core.app.middleware.auth0_middleware", "-W", "error::DeprecationWarning")

    assert imported.returncode == 0, imported.stderr
    assert imported.stdout.strip().splitlines()[-1] == "agentflow"
    assert strict.returncode != 0
    assert "app.middleware.auth0_middleware is deprecated" in strict.stderr


@pytest.mark.parametrize("fixed", ["tenant-good", None])
async def test_sign_in_bound_member_scopes(fetched_jwks, monkeypatch, fixed):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.endpoints.member_access import router
    from agentflow_core.database.connection import get_current_tenant
    from agentflow_core.plugins import ScopeLevel
    from agentflow_core.plugins.registry import plugin_registry

    class Directory:
        scope_levels = (ScopeLevel("location", "Location", can_enter=True),)

        async def list_scope_options(self, *, principal, parent):
            assert principal.subject == "u"
            assert principal.tenant_name == get_current_tenant() == "tenant-good"
            return ()

    _trust(monkeypatch, user=[_entry()], tenant_claim=["tenant"], default_tenant=fixed)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "default")
    monkeypatch.setattr(plugin_registry, "get_scope_directory_provider", lambda _: Directory())
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for claims, status in [({} if fixed else {"tenant": "tenant-good"}, 200), ({"tenant": "other"}, 403)]:
            token = SIGNER.token({"sub": "u", **claims})
            response = await client.get(
                "/api/v1/scopes",
                headers={
                    "authorization": f"Bearer {token}",
                    **({"snc-tenant": "tenant-good"} if status == 403 else {}),
                },
            )
            assert response.status_code == status, response.text
            if status == 200:
                assert response.json()["items"] == []
            else:
                assert response.json()["code"] == "discovery_no_access"

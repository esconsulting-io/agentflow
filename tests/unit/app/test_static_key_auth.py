"""User tokens signed with a static key (AGENTFLOW_AUTH_STATIC_*): verification, routing, rotation and startup checks.

Tokens are really signed and travel the real verification path. ``fetched_jwks`` records any JWKS request, which a
static-key token must never cause.
"""

from __future__ import annotations

from base64 import urlsafe_b64encode
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json

from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from fastapi.security import HTTPAuthorizationCredentials
import jwt
from jwt.algorithms import ECAlgorithm, OKPAlgorithm, RSAAlgorithm
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from app.api_errors import ApiError
from app.middleware.auth import (
    dependencies as auth_dependencies,
    startup as auth_startup,
    tenant as auth_tenant,
    trust as auth_trust,
)
from config.auth_static import StaticKeyConfiguration
import config.settings as config_settings
from config.settings import Settings
from framework.execution.runtime_session_tokens import RUNTIME_LOCAL_SESSION_SECRET
from framework.security.jwks_clients import jwks_clients
from framework.security.redaction import redact_text
from tests.fixtures.signed_tokens import LegacyAuth0Issuer, signing_jwks

ISSUER = "https://backend.example.test"
AUDIENCE = "agentflow"
SECRET = "the-current-static-key-secret-for-tests-only-long-enough-for-hs512"
PREVIOUS_SECRET = "the-previous-static-key-secret-for-tests-only"
RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PREVIOUS_RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())
ED25519_KEY = ed25519.Ed25519PrivateKey.generate()


def _pem(private_key) -> str:
    return private_key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()


def _private_pem(private_key) -> str:
    return private_key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


def _values(**values: str | None) -> dict[str, str | SecretStr | None]:
    """Every AGENTFLOW_AUTH_STATIC_* field: a complete HS256 configuration unless ``values`` overrides it."""
    fields = {
        **dict.fromkeys(StaticKeyConfiguration.__annotations__),
        "AGENTFLOW_AUTH_STATIC_ISSUER": ISSUER,
        "AGENTFLOW_AUTH_STATIC_AUDIENCES": json.dumps([AUDIENCE]),
        "AGENTFLOW_AUTH_STATIC_ALGORITHM": "HS256",
        "AGENTFLOW_AUTH_STATIC_SECRET": SECRET,
        **{f"AGENTFLOW_AUTH_STATIC_{name}": value for name, value in values.items()},
    }
    return {
        name: SecretStr(value) if value is not None and name.endswith(("_SECRET", "_KEY")) else value
        for name, value in fields.items()
    }


@pytest.fixture
def fetched_jwks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    fetched: list[str] = []

    async def fetch_jwks(url: str) -> dict:
        fetched.append(url)
        return signing_jwks()

    monkeypatch.setattr(auth_trust, "fetch_jwks", fetch_jwks)
    monkeypatch.setattr(jwks_clients, "by_key", {})
    return fetched


@pytest.fixture
def static_key(monkeypatch: pytest.MonkeyPatch, fetched_jwks: list[str]) -> Callable[..., None]:
    """Configure the static-key issuer as the only trust, with the tenant in a flat ``tenant`` claim."""
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)
    for name, value in {
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": None,
        "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": None,
        "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": None,
        "AGENTFLOW_AUTH_TENANT_CLAIM": '["tenant"]',
        "AGENTFLOW_AUTH_DEFAULT_TENANT": None,
        "AGENTFLOW_ADMIN_AUTH_PROVIDER": "default",
        "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED": True,
    }.items():
        monkeypatch.setattr(config_settings.settings, name, value)

    def configure(**values: str | None) -> None:
        for name, value in _values(**values).items():
            monkeypatch.setattr(config_settings.settings, name, value)

    configure()
    return configure


def _claims(**claims: object) -> dict[str, object]:
    now = datetime.now(timezone.utc)
    defaults = {"iss": ISSUER, "aud": AUDIENCE, "sub": "user-1", "exp": now + timedelta(minutes=5), "tenant": "acme"}
    return {name: value for name, value in {**defaults, **claims}.items() if value is not None}


def _token(*, key=SECRET, algorithm: str = "HS256", headers: dict[str, str] | None = None, **claims: object) -> str:
    return jwt.encode(_claims(**claims), key, algorithm=algorithm, headers=headers)


def _request() -> Request:
    return Request({"type": "http", "headers": []})


def _bearer(token: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)


async def _user(token: str):
    return await auth_dependencies.get_current_user(_request(), _bearer(token))


async def _refusal(token: str) -> tuple[int, str]:
    """The status and error code both the user and the principal dependency refuse ``token`` with."""
    refusals = set()
    for dependency in (auth_dependencies.get_current_user, auth_dependencies.get_current_principal):
        with pytest.raises(ApiError) as error:
            await dependency(_request(), _bearer(token))
        refusals.add((error.value.status_code, error.value.code))
    assert len(refusals) == 1
    return refusals.pop()


# --- accepted tokens --------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "algorithm, signing_key, configured",
    [
        ("HS256", SECRET, {}),
        ("HS512", SECRET, {}),
        ("RS256", RSA_KEY, {"SECRET": None, "PUBLIC_KEY": _pem(RSA_KEY)}),
        ("PS256", RSA_KEY, {"SECRET": None, "PUBLIC_KEY": RSAAlgorithm.to_jwk(RSA_KEY.public_key())}),
        ("ES256", EC_KEY, {"SECRET": None, "PUBLIC_KEY": _pem(EC_KEY)}),
        ("ES256", EC_KEY, {"SECRET": None, "PUBLIC_KEY": ECAlgorithm.to_jwk(EC_KEY.public_key())}),
        ("EdDSA", ED25519_KEY, {"SECRET": None, "PUBLIC_KEY": OKPAlgorithm.to_jwk(ED25519_KEY.public_key())}),
    ],
    ids=["HS256", "HS512", "RS256-pem", "PS256-jwk", "ES256-pem", "ES256-jwk", "EdDSA-jwk"],
)
async def test_a_static_key_token_signs_in_its_user_without_a_jwks(
    static_key, fetched_jwks, monkeypatch, algorithm, signing_key, configured
):
    static_key(ALGORITHM=algorithm, **configured)
    monkeypatch.setattr(auth_startup, "settings", config_settings.settings)
    auth_startup.report_auth_configuration()

    principal = await _user(_token(key=signing_key, algorithm=algorithm, scope="agentflow:admin", iss=f"{ISSUER}/"))

    # afp:v1:human:<jwt>:<https://backend.example.test>:<user-1>
    assert principal.identity.user_id == "afp:v1:human:and0:aHR0cHM6Ly9iYWNrZW5kLmV4YW1wbGUudGVzdA:dXNlci0x"
    assert principal.tenant_name == "acme"
    assert principal.token_scopes == ("agentflow:admin",)
    assert fetched_jwks == []


async def test_the_default_tenant_applies_to_static_key_tokens(static_key, monkeypatch):
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_DEFAULT_TENANT", "acme")

    assert (await _user(_token(tenant=None))).tenant_name == "acme"
    assert await _refusal(_token(tenant="other")) == (403, "tenant_mapping_invalid")


@pytest.mark.protected_behavior("static-key-rate-limit-subject-is-the-principal-id")
async def test_the_rate_limit_subject_of_a_static_key_token_is_the_downstream_principal_id(static_key):
    static_key(PROVIDER="acme-backend")
    token = _token()
    request = _request()

    assert await auth_dependencies.verified_tenant_from_token(request, token) == "acme"
    subject = auth_dependencies.cached_rate_limit_subject(request, token)
    principal = await auth_dependencies.get_current_user(request, _bearer(token))

    assert principal.identity.provider == "acme-backend"
    assert subject == principal.identity.user_id


# --- refused tokens ---------------------------------------------------------------------------------------------------


@pytest.mark.protected_behavior("static-key-claims-and-signature-are-required")
@pytest.mark.parametrize(
    "token, code",
    [
        (lambda: _token(key=PREVIOUS_SECRET), "user_token_invalid"),
        (lambda: _token(exp=datetime.now(timezone.utc) - timedelta(minutes=1)), "user_token_expired"),
        (lambda: _token(exp=None), "user_token_invalid"),
        (lambda: _token(aud=None), "user_token_invalid"),
        (lambda: _token(sub=None), "user_token_invalid"),
        (lambda: _token(aud="another-api"), "user_token_invalid"),
        (lambda: _token(algorithm="HS512"), "user_token_invalid"),
        (lambda: jwt.encode(_claims(), None, algorithm="none"), "user_token_invalid"),
        (lambda: _token(iss=None), "token_issuer_invalid"),
        (lambda: _token(iss="https://another.example.test"), "token_issuer_invalid"),
        (lambda: _token(iss=f" {ISSUER}"), "user_token_invalid"),
    ],
    ids=[
        "wrong-secret",
        "expired",
        "no-exp",
        "no-aud",
        "no-sub",
        "wrong-aud",
        "another-hmac-algorithm",
        "alg-none",
        "no-iss",
        "unknown-iss",
        "padded-iss",
    ],
)
async def test_a_static_key_token_without_a_valid_signature_and_every_required_claim_is_refused(
    static_key, fetched_jwks, token, code
):
    assert await _refusal(token()) == (401, code)
    assert fetched_jwks == []


def _forge_hs256(claims: dict[str, object], secret: bytes) -> str:
    """Sign with HMAC over any bytes; PyJWT refuses a public key as an HMAC secret when encoding."""

    def segment(value: bytes) -> bytes:
        return urlsafe_b64encode(value).rstrip(b"=")

    payload = {name: value.timestamp() if isinstance(value, datetime) else value for name, value in claims.items()}
    signing_input = b".".join(segment(json.dumps(part).encode()) for part in ({"alg": "HS256", "typ": "JWT"}, payload))
    return b".".join((signing_input, segment(hmac.new(secret, signing_input, hashlib.sha256).digest()))).decode()


@pytest.mark.protected_behavior("static-public-key-refuses-hmac-over-the-public-key")
async def test_a_static_public_key_never_verifies_an_hmac_token_signed_with_it(static_key):
    static_key(ALGORITHM="RS256", SECRET=None, PUBLIC_KEY=_pem(RSA_KEY))

    assert await _refusal(_forge_hs256(_claims(), _pem(RSA_KEY).encode())) == (401, "user_token_invalid")


@pytest.mark.protected_behavior("static-key-refuses-runtime-session-tokens")
async def test_a_runtime_session_token_signed_with_the_static_key_is_refused(static_key):
    assert await _refusal(_token(token_use="runtime_session")) == (401, "user_token_invalid")


@pytest.mark.protected_behavior("static-key-token-is-never-a-machine-credential")
@pytest.mark.parametrize("claims", [{"gty": "client-credentials"}, {"sub": "svc-client@clients"}], ids=["gty", "sub"])
async def test_a_static_key_token_shaped_like_a_machine_credential_is_neither_a_user_nor_a_machine(static_key, claims):
    assert await _refusal(_token(**claims)) == (403, "machine_token_forbidden")


@pytest.mark.protected_behavior("static-key-and-jwks-verifiers-never-fall-back-to-each-other")
async def test_the_issuer_alone_picks_the_static_or_the_jwks_verifier(static_key, fetched_jwks, monkeypatch):
    idp = LegacyAuth0Issuer(issuer="https://idp.example.test", audience=AUDIENCE)
    trusted = [{"issuer": idp.issuer, "audiences": [AUDIENCE], "provider": "keycloak"}]
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", json.dumps(trusted))

    # Signed by the identity provider, but for the static issuer: the static verifier refuses it and fetches no key.
    assert await _refusal(idp.token(_claims())) == (401, "user_token_invalid")
    assert fetched_jwks == []
    # Signed with the static secret, but for the identity provider's issuer and one of its key IDs.
    idp_key_id = {"kid": signing_jwks()["keys"][0]["kid"]}
    assert await _refusal(_token(iss=idp.issuer, headers=idp_key_id)) == (401, "user_token_invalid")
    # Each verifier still accepts its own issuer's token and labels it with its own provider.
    assert (await _user(_token())).identity.provider == "jwt"
    assert (await _user(idp.token({"sub": "user-1", "tenant": "acme"}))).identity.provider == "keycloak"


# --- rotation ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "algorithm, previous_key, configured",
    [
        ("HS256", PREVIOUS_SECRET, {"PREVIOUS_SECRET": PREVIOUS_SECRET}),
        (
            "RS256",
            PREVIOUS_RSA_KEY,
            {"SECRET": None, "PUBLIC_KEY": _pem(RSA_KEY), "PREVIOUS_PUBLIC_KEY": _pem(PREVIOUS_RSA_KEY)},
        ),
    ],
    ids=["secret", "public-key"],
)
async def test_a_previous_key_keeps_unexpired_tokens_valid_until_it_is_removed(
    static_key, algorithm, previous_key, configured
):
    static_key(ALGORITHM=algorithm, **configured)
    token = _token(key=previous_key, algorithm=algorithm)
    expired = _token(key=previous_key, algorithm=algorithm, exp=datetime.now(timezone.utc) - timedelta(minutes=1))
    current_key = SECRET if algorithm == "HS256" else RSA_KEY

    assert (await _user(token)).identity.subject == "user-1"
    assert (await _user(_token(key=current_key, algorithm=algorithm))).identity.subject == "user-1"
    assert await _refusal(expired) == (401, "user_token_expired")

    static_key(ALGORITHM=algorithm, **{**configured, "PREVIOUS_SECRET": None, "PREVIOUS_PUBLIC_KEY": None})
    assert await _refusal(token) == (401, "user_token_invalid")


# --- startup checks ---------------------------------------------------------------------------------------------------


def _start(monkeypatch: pytest.MonkeyPatch, configured: dict[str, object]) -> None:
    monkeypatch.setattr(auth_startup, "settings", Settings(_env_file=None, **configured))
    auth_startup.report_auth_configuration()


def _startup_error(monkeypatch: pytest.MonkeyPatch, configured: dict[str, object], match: str) -> str:
    """The error that stops startup, which must reach the logs with nothing for the redactor to remove."""
    with pytest.raises(RuntimeError, match=match) as error:
        _start(monkeypatch, configured)
    message = str(error.value)
    assert redact_text(message) == message
    return message


_PEM_BODY = "".join(_pem(RSA_KEY).splitlines()[1:-1])
_UNPADDED_PEM_BODY = "".join(_pem(EC_KEY).splitlines()[1:-1]).rstrip("=")


@pytest.mark.protected_behavior("static-secret-refuses-a-public-key")
@pytest.mark.parametrize("setting", ["SECRET", "PREVIOUS_SECRET"])
@pytest.mark.parametrize(
    "document",
    [
        _pem(RSA_KEY).strip(),
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        _PEM_BODY,
        _PEM_BODY.replace("+", "-").replace("/", "_"),
        _UNPADDED_PEM_BODY,
        RSAAlgorithm.to_jwk(RSA_KEY.public_key()),
    ],
    ids=["pem", "pem-first-line", "pem-body", "base64url-body", "unpadded-body", "jwk"],
)
def test_startup_refuses_a_public_key_as_the_static_secret_without_printing_it(monkeypatch, setting, document):
    message = _startup_error(
        monkeypatch, _values(**{setting: document}), f"AGENTFLOW_AUTH_STATIC_{setting} holds a public key"
    )

    assert document not in message


@pytest.mark.protected_behavior("static-secret-never-signs-agentflow-tokens")
@pytest.mark.parametrize("setting", ["SECRET", "PREVIOUS_SECRET"])
@pytest.mark.parametrize(
    "own_secret, named",
    [
        ({"AGENTFLOW_RUNTIME_SESSION_SECRET": PREVIOUS_SECRET}, "AGENTFLOW_RUNTIME_SESSION_SECRET"),
        ({"AGENTFLOW_RUNTIME_SESSION_SECRET": f"{PREVIOUS_SECRET}\n"}, "AGENTFLOW_RUNTIME_SESSION_SECRET"),
        ({"AGENT_MCP_TOKEN_SECRET": PREVIOUS_SECRET}, "AGENT_MCP_TOKEN_SECRET"),
        ({}, "built-in local-development runtime session secret"),
    ],
    ids=["runtime-session", "runtime-session-padded", "agent-mcp", "built-in-local"],
)
def test_startup_refuses_a_static_secret_that_signs_agentflows_own_tokens(monkeypatch, setting, own_secret, named):
    shared = PREVIOUS_SECRET if own_secret else RUNTIME_LOCAL_SESSION_SECRET

    message = _startup_error(
        monkeypatch,
        {**_values(**{setting: shared}), **own_secret},
        f"AGENTFLOW_AUTH_STATIC_{setting} must differ from .*{named}",
    )

    assert shared not in message


@pytest.mark.parametrize("setting", ["PUBLIC_KEY", "PREVIOUS_PUBLIC_KEY"])
@pytest.mark.parametrize(
    "algorithm, document, reason",
    [
        ("RS256", _pem(EC_KEY), "is not a public key for RS256"),
        ("ES384", _pem(EC_KEY), "is not a public key for ES384"),
        ("RS256", _pem(RSA_KEY).replace("\n", "\\n"), "is not a public key for RS256"),
        ("RS256", "", "is not a public key for RS256"),
        ("RS256", _private_pem(RSA_KEY), "holds a private key"),
        ("RS256", RSAAlgorithm.to_jwk(RSA_KEY), "holds a private key"),
        ("RS256", json.dumps({"kty": "oct", "k": "c2VjcmV0"}), "is not a public key for RS256"),
        ("RS256", json.dumps(signing_jwks()), "must hold one JWK object"),
        ("RS512", json.dumps(signing_jwks()["keys"][0]), "JWK whose alg is not 'RS512'"),
        ("RS256", json.dumps(signing_jwks()["keys"][0] | {"use": "enc"}), "JWK whose use is not 'sig'"),
        (
            "RS256",
            _pem(rsa.generate_private_key(public_exponent=65537, key_size=1024)),
            "is too weak",
        ),
    ],
    ids=[
        "ec-key-for-rsa",
        "wrong-curve",
        "pem-escaped-line-breaks",
        "empty",
        "private-pem",
        "private-jwk",
        "symmetric-jwk",
        "jwk-set",
        "jwk-for-another-algorithm",
        "jwk-for-encryption",
        "rsa-1024",
    ],
)
def test_startup_refuses_a_static_public_key_that_cannot_verify_the_algorithm(
    monkeypatch, setting, algorithm, document, reason
):
    current = _pem(ec.generate_private_key(ec.SECP384R1())) if algorithm == "ES384" else _pem(RSA_KEY)
    keys = {"SECRET": None, "PUBLIC_KEY": current, setting: document}

    message = _startup_error(
        monkeypatch, _values(ALGORITHM=algorithm, **keys), f"AGENTFLOW_AUTH_STATIC_{setting} .*{reason}"
    )

    assert not document or document not in message

"""Signed legacy Auth0 tokens that travel the real JWKS verification path.

Tests mint RS256 tokens for a trusted issuer instead of replacing the middleware's verifiers. Only PyJWT's
JWKS network fetch (``fetch_jwks``) is faked, so signature, audience, issuer, expiry and credential-class
checks all run for real.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
import json

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt
from jwt.algorithms import RSAAlgorithm
from pydantic import SecretStr
import pytest

from agentflow_core.app.middleware.auth import trust as auth_trust
import agentflow_core.config.settings as config_settings
from agentflow_core.execution.runtime_session_tokens import (
    RUNTIME_SESSION_TOKEN_USE,
    runtime_session_audiences,
    runtime_session_issuers,
)
from agentflow_core.security.jwks_clients import jwks_clients

LEGACY_AUTH0_ISSUER = "https://tenant.auth0.test/"
LEGACY_AUTH0_AUDIENCE = "https://api.agentflow.test"
_KID = "legacy-auth0-test-kid"


@cache
def _signing_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def signing_jwks() -> dict:
    """The public JWKS that verifies every token these fixtures sign."""
    public_jwk = json.loads(RSAAlgorithm.to_jwk(_signing_key().public_key()))
    public_jwk.update({"kid": _KID, "use": "sig", "alg": "RS256"})
    return {"keys": [public_jwk]}


@dataclass(frozen=True)
class LegacyAuth0Issuer:
    issuer: str = LEGACY_AUTH0_ISSUER
    audience: str = LEGACY_AUTH0_AUDIENCE

    def token(self, claims: dict, *, expires_in: timedelta = timedelta(minutes=5)) -> str:
        """Sign ``claims`` as this issuer. ``iss``/``aud``/``iat``/``exp`` default unless ``claims`` sets them."""
        now = datetime.now(timezone.utc)
        payload = {"iss": self.issuer, "aud": self.audience, "iat": now, "exp": now + expires_in, **claims}
        return jwt.encode(payload, _signing_key(), algorithm="RS256", headers={"kid": _KID})

    def machine_token(self, claims: dict | None = None) -> str:
        """Sign a client-credentials token; ``claims`` override the machine defaults."""
        return self.token({"gty": "client-credentials", "sub": "svc-client@clients", **(claims or {})})


@pytest.fixture
def legacy_auth0(monkeypatch: pytest.MonkeyPatch) -> Iterator[LegacyAuth0Issuer]:
    """Trust one legacy Auth0 issuer for user and machine tokens and serve its JWKS locally."""
    issuer = LegacyAuth0Issuer()
    trusted = f"{issuer.issuer}|{issuer.audience}"
    monkeypatch.setattr(config_settings.settings, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", trusted)
    monkeypatch.setattr(config_settings.settings, "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", trusted)
    monkeypatch.setattr(config_settings.settings, "AUTH0_ALGORITHMS", ["RS256"])
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE", None)
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED", True)
    jwks = signing_jwks()

    async def fetch_jwks(_url: str) -> dict:
        return jwks

    monkeypatch.setattr(auth_trust, "fetch_jwks", fetch_jwks)
    monkeypatch.setattr(jwks_clients, "by_key", {})
    yield issuer


@pytest.fixture
def fetched_jwks(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Serve the signing JWKS from any URL and record which URLs were fetched."""
    fetched: list[str] = []
    jwks = signing_jwks()

    async def fetch_jwks(url: str) -> dict:
        fetched.append(url)
        return jwks

    monkeypatch.setattr(auth_trust, "fetch_jwks", fetch_jwks)
    monkeypatch.setattr(jwks_clients, "by_key", {})
    return fetched


RUNTIME_SESSION_TEST_SECRET = "runtime-session-test-secret"


@pytest.fixture
def runtime_session_signer(monkeypatch: pytest.MonkeyPatch):
    """Configure a runtime-session secret and return a function that signs runtime session claims with it."""
    monkeypatch.setattr(
        config_settings.settings, "AGENTFLOW_RUNTIME_SESSION_SECRET", SecretStr(RUNTIME_SESSION_TEST_SECRET)
    )

    def sign(claims: dict, *, expires_in: timedelta = timedelta(minutes=5)) -> str:
        now = datetime.now(timezone.utc)
        payload = {
            "iss": runtime_session_issuers()[0],
            "aud": runtime_session_audiences()[0],
            "token_use": RUNTIME_SESSION_TOKEN_USE,
            "iat": now,
            "exp": now + expires_in,
            **claims,
        }
        return jwt.encode(payload, RUNTIME_SESSION_TEST_SECRET, algorithm="HS256")

    return sign

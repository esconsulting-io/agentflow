"""Trusted issuers and their signing keys: trust entries, JWKS clients, OIDC discovery and issuer normalization.

Built-in user and machine trust comes from ``AGENTFLOW_AUTH_{USER,M2M}_TRUSTED_ISSUERS`` or, until ES-1136, the
deprecated ``AUTH0_{USER,M2M}_TRUSTED_ISSUER_AUDIENCES`` lists, whose entries are labelled provider ``auth0`` and use
``AUTH0_ALGORITHMS`` and the Auth0 client-credentials rule. Both sources yield ``IssuerEntry`` values.

The static-key issuer (``AGENTFLOW_AUTH_STATIC_*``) is trusted separately: ``static_keys`` verifies its tokens, and
``user_principal_issuers`` adds it to the issuers that label user principals.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

import jwt
from jwt import PyJWK

from agentflow_core.app.api_errors import ApiError
from agentflow_core.config.auth_issuers import (
    M2M_ISSUERS_SETTING,
    USER_ISSUERS_SETTING,
    IssuerEntry,
    MachineWhen,
    issuer_key,
    parse_issuer_entries,
)
from agentflow_core.config.auth_settings import user_issuer_keys
from agentflow_core.config.auth_static import StaticKeyIssuer, static_key_issuer
from agentflow_core.config.settings import local_development_features_enabled, production_like_environment, settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.llm.http_client import fetch_jwks, fetch_openid_configuration
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.jwks import AsyncJwksCache
from agentflow_core.security.jwks_clients import jwks_clients as _jwks
from agentflow_core.security.oidc_discovery import OidcDiscoveryCache
from agentflow_core.security.redaction import redact_text

logger = get_logger()

# The provider label of every principal verified through a deprecated AUTH0_* trust list. PrincipalRefs embed it, so
# changing it would change every existing afp:v1 principal ID.
LEGACY_PROVIDER = "auth0"


def _report_stale_discovery(issuer: str, failure: str) -> None:
    logger.warning(
        f"OIDC discovery refresh failed for trusted issuer {issuer}; its last checked metadata stays in use: "
        f"{redact_text(failure, max_chars=500)}",
        event="auth.oidc_discovery.refresh_failed",
        data={"issuer": issuer},
    )


# The process's OIDC discovery cache for trusted issuers with ``discovery: true``.
oidc_discovery = OidcDiscoveryCache(
    fetch=fetch_openid_configuration,
    allow_private_network=local_development_features_enabled,
    on_stale_metadata=_report_stale_discovery,
)


@dataclass(frozen=True)
class Auth0TrustEntry:
    issuer: str
    audiences: tuple[str, ...]


@dataclass(frozen=True)
class AuthServiceTrustConfig:
    issuer: str
    audiences: tuple[str, ...]
    jwks_url: str


def _issuer_cache_key(issuer: str) -> str:
    return issuer_key(issuer)


def _parse_auth_service_audiences(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    audiences = tuple(item for item in raw.replace(",", " ").replace(";", " ").split() if item)
    return audiences


def _auth_service_jwks_url_for_issuer(issuer: str) -> str:
    return f"{issuer.strip().rstrip('/')}/.well-known/jwks.json"


def _get_auth_service_trust_config() -> AuthServiceTrustConfig:
    issuer = (settings.AUTH_SERVICE_ISSUER or "").strip()
    audiences = _parse_auth_service_audiences(settings.AUTH_SERVICE_AUDIENCE)
    if not issuer or not audiences:
        raise ApiError(503, ErrorCode.AUTH_SERVICE_UNCONFIGURED, "Auth-service token verification is not configured.")
    jwks_url = (settings.AUTH_SERVICE_JWKS_URL or "").strip()
    if not jwks_url:
        jwks_url = _auth_service_jwks_url_for_issuer(issuer)
    return AuthServiceTrustConfig(issuer=issuer, audiences=audiences, jwks_url=jwks_url)


def _unverified_token_claims(token: str) -> dict | None:
    try:
        claims = jwt.decode(
            token,
            options={
                "verify_signature": False,
                "verify_exp": False,
                "verify_aud": False,
                "verify_iss": False,
            },
        )
    except jwt.InvalidTokenError:
        return None
    return claims if isinstance(claims, dict) else None


def _matches_configured_auth_service_issuer(claims: dict | None) -> bool:
    if not isinstance(claims, dict):
        return False
    configured_issuer = (settings.AUTH_SERVICE_ISSUER or "").strip()
    if not configured_issuer:
        return False
    token_issuer = str(claims.get("iss") or "").strip()
    return bool(token_issuer and _issuer_cache_key(token_issuer) == _issuer_cache_key(configured_issuer))


def _parse_trusted_issuer_audiences(raw: str | None, *, setting_name: str) -> list[Auth0TrustEntry]:
    """Parse issuer-bound audience entries from ``issuer|audience[;audience]`` CSV."""
    if not raw:
        return []

    entries: list[Auth0TrustEntry] = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        issuer, separator, audience_blob = item.partition("|")
        issuer = issuer.strip()
        audiences = tuple(audience for audience in audience_blob.replace(";", " ").split() if audience)
        if not separator or not issuer or not audiences:
            raise ApiError(
                503, ErrorCode.ISSUER_CONFIG_INVALID, f"{setting_name} must use issuer|audience[;audience] entries."
            )
        entries.append(Auth0TrustEntry(issuer=issuer, audiences=audiences))
    return entries


@dataclass(frozen=True)
class TrustedIssuers:
    """The trusted issuers of one credential class, and whether they come from a deprecated AUTH0_* list (or none)."""

    entries: tuple[IssuerEntry, ...]
    deprecated: bool

    def entry_for(self, issuer: object) -> IssuerEntry | None:
        """The entry whose issuer equals ``issuer`` after normalization."""
        if not isinstance(issuer, str) or not issuer.strip():
            return None
        key = issuer_key(issuer)
        return next((entry for entry in self.entries if issuer_key(entry.issuer) == key), None)


def _trusted_issuers(credential: Literal["user", "machine"]) -> TrustedIssuers:
    if credential == "user":
        setting, raw = USER_ISSUERS_SETTING, settings.AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS
        legacy_setting, legacy_raw = "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", settings.AUTH0_USER_TRUSTED_ISSUER_AUDIENCES
    else:
        setting, raw = M2M_ISSUERS_SETTING, settings.AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS
        legacy_setting, legacy_raw = "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES", settings.AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES
    if raw and legacy_raw:
        raise ApiError(
            503, ErrorCode.ISSUER_CONFIG_INVALID, f"{legacy_setting} and {setting} are both set; set only {setting}."
        )
    if not raw:
        legacy_machine_when: MachineWhen | None = "auth0_client_credentials" if credential == "machine" else None
        algorithms = tuple(settings.AUTH0_ALGORITHMS)
        entries = tuple(
            IssuerEntry(
                issuer=entry.issuer,
                audiences=entry.audiences,
                provider=LEGACY_PROVIDER,
                algorithms=algorithms,
                machine_when=legacy_machine_when,
            )
            for entry in _parse_trusted_issuer_audiences(legacy_raw, setting_name=legacy_setting)
        )
        return TrustedIssuers(entries=entries, deprecated=True)
    local_development, production_like = local_development_features_enabled(), production_like_environment()
    try:
        shared = (
            user_issuer_keys(settings, local_development=local_development, production_like=production_like)
            if credential == "machine"
            else frozenset()
        )
        entries = parse_issuer_entries(
            raw,
            setting_name=setting,
            machine=credential == "machine",
            shared_issuers=shared,
            local_development=local_development,
            production_like=production_like,
        )
    except RuntimeError as exc:
        raise ApiError(503, ErrorCode.ISSUER_CONFIG_INVALID, f"{setting} is invalid.") from exc
    return TrustedIssuers(entries=entries, deprecated=False)


def user_trusted_issuers() -> TrustedIssuers:
    return _trusted_issuers("user")


def m2m_trusted_issuers() -> TrustedIssuers:
    return _trusted_issuers("machine")


def static_key_trust() -> StaticKeyIssuer | None:
    """The static-key issuer, or None when ``AGENTFLOW_AUTH_STATIC_*`` is unset."""
    try:
        return static_key_issuer(settings)
    except RuntimeError as exc:
        raise ApiError(503, ErrorCode.ISSUER_CONFIG_INVALID, "AGENTFLOW_AUTH_STATIC_* is invalid.") from exc


def claimed_static_key_issuer(claims: dict | None) -> StaticKeyIssuer | None:
    """The static-key issuer when unverified ``claims`` name it: only the static-key verifier accepts its tokens."""
    static = static_key_trust()
    if static is None or not isinstance(claims, dict) or not static.issued(claims.get("iss")):
        return None
    return static


def user_principal_issuers() -> TrustedIssuers:
    """Every issuer whose verified tokens are users: the user trust list plus the static-key issuer.

    For the provider label and tenant claim of already verified claims. The static-key entry lists no algorithms, so a
    JWKS verifier given it would accept nothing.
    """
    trusted = user_trusted_issuers()
    static = static_key_trust()
    if static is None:
        return trusted
    entry = IssuerEntry(issuer=static.issuer, audiences=static.audiences, provider=static.provider, algorithms=())
    return replace(trusted, entries=(*trusted.entries, entry))


def credential_provider(trusted: TrustedIssuers, claims: dict) -> str:
    """The PrincipalRef provider for verified built-in claims: the issuer entry's, else ``auth0`` for deprecated trust.

    Principals built outside token verification (the agent MCP snapshot) may name an issuer the deprecated lists do
    not; they keep ``auth0`` as before. With AGENTFLOW_AUTH_* trust an unknown issuer has no provider and is refused.
    """
    entry = trusted.entry_for(claims.get("iss"))
    if entry is not None:
        return entry.provider
    if trusted.deprecated:
        return LEGACY_PROVIDER
    raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, "Verified token issuer is not a trusted issuer.")


def machine_when_matches(machine_when: MachineWhen | None, claims: dict) -> bool:
    """Whether ``claims`` are a machine credential under an M2M issuer entry's ``machine_when`` rule."""
    if machine_when is None:
        return False
    if machine_when == "all":
        return True
    if machine_when == "auth0_client_credentials":
        return _is_machine_token_payload(claims)
    value = claims.get(machine_when.claim)
    return isinstance(value, str) and value in machine_when.values


def is_machine_credential(claims: dict) -> bool:
    """Whether a token is a machine credential: the Auth0 client-credentials shape, or its M2M entry's rule.

    Deprecated M2M entries all use the client-credentials shape, so only AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS is read.
    """
    if _is_machine_token_payload(claims):
        return True
    if not settings.AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS:
        return False
    entry = m2m_trusted_issuers().entry_for(claims.get("iss"))
    return entry is not None and machine_when_matches(entry.machine_when, claims)


async def signing_key_for_entry(entry: IssuerEntry, token: str) -> PyJWK:
    """The key that signed ``token`` from the entry's key set: ``jwks_url``, discovery, or ``{issuer}/.well-known``.

    Discovery raises ``OidcDiscoveryError``; there is no fallback to the default JWKS path.
    """
    if entry.jwks_url is not None:
        client = _get_jwks_client_for_url(entry.jwks_url)
    elif entry.discovery:
        metadata = await oidc_discovery.metadata(entry.issuer)
        client = _get_jwks_client_for_url(metadata.jwks_uri)
    else:
        client = _get_jwks_client_for_issuer(entry.issuer)
    return await client.signing_key(token)


def _get_jwks_client_for_issuer(issuer: str) -> AsyncJwksCache:
    issuer = _issuer_cache_key(issuer)
    cached = _jwks.by_key.get(issuer)
    if cached is None:
        # Known kids are served from memory; an unknown kid (key rotation) refreshes the set, rate-limited.
        cached = _jwks.by_key[issuer] = AsyncJwksCache(f"{issuer}/.well-known/jwks.json", fetch=fetch_jwks)
    return cached


def _get_jwks_client_for_url(jwks_url: str) -> AsyncJwksCache:
    cache_key = f"jwks:{jwks_url.strip()}"
    cached = _jwks.by_key.get(cache_key)
    if cached is None:
        cached = _jwks.by_key[cache_key] = AsyncJwksCache(jwks_url.strip(), fetch=fetch_jwks)
    return cached


_CLIENT_CREDENTIALS_GRANTS = frozenset({"client-credentials", "client_credentials"})


def _is_machine_token_payload(payload: dict) -> bool:
    """Whether a payload has the Auth0 client-credentials shape. ``gty`` is one grant type or a list of them."""
    raw_grants = payload.get("gty")
    grants = raw_grants if isinstance(raw_grants, list) else [raw_grants]
    subject = str(payload.get("sub") or "").strip().lower()
    return subject.endswith("@clients") or any(
        isinstance(grant, str) and grant.strip().lower() in _CLIENT_CREDENTIALS_GRANTS for grant in grants
    )


def _verified_issuer(claims: dict, *, fallback: str | None = None, detail: str) -> str:
    issuer = claims.get("iss") or fallback
    if not isinstance(issuer, str) or not issuer.strip():
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, detail)
    return _issuer_cache_key(issuer)

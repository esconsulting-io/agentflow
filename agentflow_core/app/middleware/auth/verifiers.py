"""Signature verification for each bearer-token family: runtime sessions, auth service, machine and user tokens."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from fastapi import HTTPException
import jwt

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware.auth.claims import _extract_token_scopes
from agentflow_core.app.middleware.auth.trust import (
    TrustedIssuers,
    _get_auth_service_trust_config,
    _get_jwks_client_for_url,
    _issuer_cache_key,
    _unverified_token_claims,
    is_machine_credential,
    m2m_trusted_issuers,
    machine_when_matches,
    signing_key_for_entry,
    static_key_trust,
    user_trusted_issuers,
)
from agentflow_core.config.auth_issuers import IssuerEntry
from agentflow_core.config.settings import settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_session_tokens import (
    RUNTIME_SESSION_TOKEN_USE,
    RuntimeSessionError,
    runtime_session_audiences as _runtime_session_audiences,
    runtime_session_issuers as _runtime_session_issuers,
    runtime_session_secret,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.registry import is_builtin_provider
from agentflow_core.security.oidc_discovery import OidcDiscoveryError
from agentflow_core.security.redaction import exception_type_names, redact_text

logger = get_logger()


MACHINE_TOKEN_CLASSIFICATION_DETAIL = "Bearer token is not a client-credentials machine token."
MACHINE_TOKEN_ON_USER_PATH_DETAIL = "Bearer token is a client-credentials machine token."


def _runtime_session_secret() -> str:
    try:
        return runtime_session_secret()
    except RuntimeSessionError as exc:
        logger.warning("Runtime session secret unavailable", event="auth.runtime_session_secret_missing", exc_info=True)
        raise ApiError(
            exc.status_code,
            ErrorCode.RUNTIME_VERIFIER_UNCONFIGURED,
            "Runtime session token verification is not configured.",
        ) from exc


def _matches_configured_runtime_session_issuer(claims: dict | None) -> bool:
    if not isinstance(claims, dict):
        return False
    token_issuer = str(claims.get("iss") or "").strip()
    token_use = str(claims.get("token_use") or "").strip()
    if token_use != RUNTIME_SESSION_TOKEN_USE:
        return False
    token_issuer_key = _issuer_cache_key(token_issuer)
    return bool(
        token_issuer_key and any(token_issuer_key == _issuer_cache_key(issuer) for issuer in _runtime_session_issuers())
    )


_VERIFICATION_UNAVAILABLE = {
    "machine": (ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE, "Unable to verify machine token at this time."),
    "user": (ErrorCode.USER_VERIFICATION_UNAVAILABLE, "Unable to verify user token at this time."),
}


def _trusted_issuer(trusted: TrustedIssuers, token: str) -> str | None:
    """The configured issuer that ``token`` names: the operator's own setting, never text from the token."""
    entry = trusted.entry_for((_unverified_token_claims(token) or {}).get("iss"))
    return entry.issuer if entry is not None else None


def _log_verification_failure(label: str, event: str, issuer: str | None, exc: Exception) -> None:
    """Name the issuer and the exception types, never the text: PyJWT quotes the ``kid`` the token's sender chose.

    For the same reason a refusal raised for a PyJWT error drops it with ``from None``.
    """
    logger.error(
        f"{label} token verification failed",
        event=event,
        data={"issuer": issuer, "error_type": exception_type_names(exc)},
        exc_info=False,  # error() would add the active traceback.
    )


async def _verify_token_against_trust_entries(
    token: str,
    *,
    trust_entries: Sequence[IssuerEntry],
    principal_label: Literal["machine", "user"],
) -> dict:
    if principal_label == "user" and _custom_admin_auth_enabled():
        raise ApiError(401, ErrorCode.LEGACY_USER_AUTH_DISABLED, "Direct legacy user authentication is disabled.")
    if principal_label == "machine" and (
        not settings.AGENTFLOW_LEGACY_M2M_AUTH_ENABLED or _custom_machine_auth_enabled()
    ):
        raise ApiError(401, ErrorCode.LEGACY_MACHINE_AUTH_DISABLED, "Direct legacy machine authentication is disabled.")
    if not trust_entries:
        raise ApiError(
            503, ErrorCode.TOKEN_TRUST_MISSING, f"{principal_label.title()} token verification is not configured."
        )

    unverified_claims = jwt.decode(
        token,
        options={
            "verify_signature": False,
            "verify_exp": False,
            "verify_aud": False,
            "verify_iss": False,
        },
    )
    if not isinstance(unverified_claims, dict):
        raise ApiError(401, ErrorCode.TOKEN_PAYLOAD_INVALID, f"Invalid {principal_label} token payload")

    token_issuer = str(unverified_claims.get("iss") or "").strip()
    if not token_issuer:
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, f"Invalid {principal_label} token")

    token_issuer_key = _issuer_cache_key(token_issuer)
    entry = next(
        (candidate for candidate in trust_entries if _issuer_cache_key(candidate.issuer) == token_issuer_key),
        None,
    )
    if entry is None:
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, f"Invalid {principal_label} token")

    try:
        signing_key = await signing_key_for_entry(entry, token)
    except OidcDiscoveryError as exc:
        logger.warning(
            f"OIDC discovery failed for trusted issuer {entry.issuer}: {redact_text(str(exc), max_chars=500)}",
            event="auth.oidc_discovery.failed",
            data={"issuer": entry.issuer, "principal_label": principal_label},
        )
        error_code, detail = _VERIFICATION_UNAVAILABLE[principal_label]
        raise ApiError(503, error_code, detail) from exc
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=list(entry.algorithms),
        audience=list(entry.audiences),
        issuer=token_issuer,
    )
    if not isinstance(claims, dict):
        raise ApiError(401, ErrorCode.TOKEN_PAYLOAD_INVALID, f"Invalid {principal_label} token payload")
    return claims


async def _verify_auth_service_token(token: str, *, unverified_claims: dict | None = None) -> dict:
    trust_config = _get_auth_service_trust_config()
    claims_hint = unverified_claims if isinstance(unverified_claims, dict) else _unverified_token_claims(token)
    token_issuer = str((claims_hint or {}).get("iss") or "").strip()
    if not token_issuer or _issuer_cache_key(token_issuer) != _issuer_cache_key(trust_config.issuer):
        raise ApiError(401, ErrorCode.AUTH_SERVICE_TOKEN_INVALID, "Invalid auth-service token")

    try:
        jwks_client = _get_jwks_client_for_url(trust_config.jwks_url)
        signing_key = await jwks_client.signing_key(token)
        verified_claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=settings.AUTH_SERVICE_ALGORITHMS,
            audience=list(trust_config.audiences),
            issuer=token_issuer,
        )
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.AUTH_SERVICE_TOKEN_EXPIRED, "Auth-service token has expired") from None
    except jwt.InvalidTokenError:
        raise ApiError(401, ErrorCode.AUTH_SERVICE_TOKEN_INVALID, "Invalid auth-service token") from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token's header
    except Exception as exc:  # noqa: BLE001 - whatever fails here, the token is unverified
        _log_verification_failure("Auth-service", "auth.service_token.verification_failed", trust_config.issuer, exc)
        raise ApiError(
            503, ErrorCode.AUTH_SERVICE_VERIFICATION_UNAVAILABLE, "Unable to verify auth-service token at this time."
        ) from None

    if not isinstance(verified_claims, dict):
        raise ApiError(401, ErrorCode.AUTH_SERVICE_PAYLOAD_INVALID, "Invalid auth-service token payload")
    return verified_claims


async def _verify_runtime_session_token(token: str, *, unverified_claims: dict | None = None) -> dict:
    claims_hint = unverified_claims if isinstance(unverified_claims, dict) else _unverified_token_claims(token)
    if not _matches_configured_runtime_session_issuer(claims_hint):
        raise ApiError(401, ErrorCode.RUNTIME_TOKEN_INVALID, "Invalid runtime session token")

    token_issuer = str((claims_hint or {}).get("iss") or "").strip()
    try:
        verified_claims = jwt.decode(
            token,
            _runtime_session_secret(),
            algorithms=["HS256"],
            audience=list(_runtime_session_audiences()),
            issuer=token_issuer,
        )
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.RUNTIME_TOKEN_EXPIRED, "Runtime session token has expired") from None
    except jwt.InvalidTokenError:
        raise ApiError(401, ErrorCode.RUNTIME_TOKEN_INVALID, "Invalid runtime session token") from None

    if not isinstance(verified_claims, dict):
        raise ApiError(401, ErrorCode.RUNTIME_PAYLOAD_INVALID, "Invalid runtime session token payload")
    return verified_claims


async def _verify_machine_token(token: str) -> dict:
    trusted = m2m_trusted_issuers()
    try:
        claims = await _verify_token_against_trust_entries(
            token,
            trust_entries=trusted.entries,
            principal_label="machine",
        )
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.MACHINE_TOKEN_EXPIRED, "Machine token has expired") from None
    except jwt.InvalidTokenError:
        raise ApiError(401, ErrorCode.MACHINE_TOKEN_INVALID, "Invalid machine token") from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token's header
    except Exception as exc:  # noqa: BLE001 - whatever fails here, the token is unverified
        _log_verification_failure(
            "Machine", "auth.machine_token.verification_failed", _trusted_issuer(trusted, token), exc
        )
        raise ApiError(
            503, ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE, "Unable to verify machine token at this time."
        ) from None

    if not isinstance(claims, dict):
        raise ApiError(401, ErrorCode.MACHINE_PAYLOAD_INVALID, "Invalid machine token payload")
    entry = trusted.entry_for(claims.get("iss"))
    if entry is None or not machine_when_matches(entry.machine_when, claims):
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_REQUIRED, MACHINE_TOKEN_CLASSIFICATION_DETAIL)

    require_machine_scope(_extract_token_scopes(claims))
    return claims


def require_machine_scope(token_scopes: Sequence[str]) -> None:
    """Enforce ``AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE``, which also holds the deprecated AUTH0_* value, when it is set."""
    required_scope = (settings.AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE or "").strip()
    if required_scope and required_scope not in token_scopes:
        raise ApiError(
            403, ErrorCode.MACHINE_SCOPE_REQUIRED, f"Machine token is missing required scope: {required_scope}"
        )


def machine_verification_unavailable() -> ApiError:
    return ApiError(503, *_VERIFICATION_UNAVAILABLE["machine"])


async def _verify_user_token(token: str) -> dict:
    trusted = user_trusted_issuers()
    if not trusted.entries and static_key_trust() is not None:
        # The static-key issuer is the only trusted user issuer, and routing sends its tokens to its own verifier.
        raise ApiError(401, ErrorCode.TOKEN_ISSUER_INVALID, "Invalid user token")
    try:
        claims = await _verify_token_against_trust_entries(
            token,
            trust_entries=trusted.entries,
            principal_label="user",
        )
    except HTTPException:
        raise
    except jwt.ExpiredSignatureError:
        raise ApiError(401, ErrorCode.USER_TOKEN_EXPIRED, "User token has expired") from None
    except jwt.InvalidTokenError:
        raise ApiError(401, ErrorCode.USER_TOKEN_INVALID, "Invalid user token") from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token's header
    except Exception as exc:  # noqa: BLE001 - whatever fails here, the token is unverified
        _log_verification_failure("User", "auth.user_token.verification_failed", _trusted_issuer(trusted, token), exc)
        raise ApiError(
            503, ErrorCode.USER_VERIFICATION_UNAVAILABLE, "Unable to verify user token at this time."
        ) from None

    if not isinstance(claims, dict):
        raise ApiError(401, ErrorCode.USER_PAYLOAD_INVALID, "Invalid user token payload")
    if is_machine_credential(claims):
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_FORBIDDEN, MACHINE_TOKEN_ON_USER_PATH_DETAIL)
    return claims


def _custom_admin_auth_enabled() -> bool:
    return not is_builtin_provider(settings.AGENTFLOW_ADMIN_AUTH_PROVIDER)


def _custom_machine_auth_enabled() -> bool:
    return not is_builtin_provider(settings.AGENTFLOW_MACHINE_AUTH_PROVIDER)

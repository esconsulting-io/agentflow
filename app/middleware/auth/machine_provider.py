"""Machine tokens verified by an extension: the provider ``AGENTFLOW_MACHINE_AUTH_PROVIDER`` selects.

One verifier is chosen per token before anything is verified, and its refusal is final: a token this provider owns
never reaches the built-in M2M or user verifiers. The routing table is in ``docs/admin-auth-providers.md``.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Literal

from fastapi import HTTPException, Request
import jwt

from app.api_errors import ApiError
from app.middleware.auth.claims import _extract_delegated_actor_claim
from app.middleware.auth.principals import (
    _bind_principal_with_budget_identity,
    require_machine_subject_header,
    require_machine_tenant_header,
)
from app.middleware.auth.tenant import _apply_tenant_context, _apply_tenant_service_tier_context
from app.middleware.auth.trust import _is_machine_token_payload, user_trusted_issuers
from app.middleware.auth.verifiers import (
    _custom_admin_auth_enabled,
    machine_verification_unavailable,
    require_machine_scope,
)
from config.auth_issuers import issuer_key
from config.settings import settings
from framework.budget import tenant_budget_context
from framework.database.connection import validate_tenant_name
from framework.error_codes import ErrorCode
from framework.identity.principal import AuthenticatedPrincipal
from framework.observability.enhanced_logger import get_logger
from framework.plugins.contracts import AuthPrincipal
from framework.plugins.registry import PluginProviderNotFoundError, machine_token_matcher, plugin_registry
from framework.utils.principal_ref import PrincipalRef

logger = get_logger()

_ACTOR_CLAIMS = ("actor_user_id", "actor_issuer", "actor_provider")
_INVALID_TENANT = "Machine principal has an invalid tenant."


def machine_provider_owns_token(token: str, unverified_claims: dict | None) -> bool:
    """Whether the selected machine provider must verify ``token``; 503 when that cannot be decided.

    Never for AgentFlow's own tokens: the caller routes runtime, broker and static-key tokens first, and an agent MCP
    access token, which no REST route accepts, is never handed to the provider. The Auth0 client-credentials shape is
    always a machine token. Otherwise the provider's ``supports`` decides, and without it a token belongs to the
    provider unless its issuer is a trusted user issuer: the built-in user verifier could accept no other token.
    """
    if unverified_claims is not None:
        if _is_agent_mcp_token(unverified_claims):
            return False
        if _is_machine_token_payload(unverified_claims):
            return True
    provider_id = settings.AGENTFLOW_MACHINE_AUTH_PROVIDER
    try:
        matcher = machine_token_matcher(plugin_registry.get_machine_auth_provider(provider_id))
    except PluginProviderNotFoundError as exc:
        raise machine_verification_unavailable() from exc
    if matcher is None:
        if _custom_admin_auth_enabled():  # Startup refuses this pair: nothing says which provider owns the token.
            raise machine_verification_unavailable()
        return unverified_claims is None or user_trusted_issuers().entry_for(unverified_claims.get("iss")) is None
    claims = None if unverified_claims is None else MappingProxyType(unverified_claims)
    try:
        supported: object = matcher.supports(token=token, unverified_claims=claims)
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token or its claims
    except Exception as exc:  # noqa: BLE001 - an extension may raise anything
        _log_provider_failure("supports", f"raised {type(exc).__name__}")
        raise machine_verification_unavailable() from None
    if not isinstance(supported, bool):
        _log_provider_failure("supports", f"returned {type(supported).__name__}, not bool")
        raise machine_verification_unavailable()
    return supported


def _is_agent_mcp_token(unverified_claims: dict) -> bool:
    """Whether AgentFlow's agent MCP server issued the token.

    The issuer alone cannot say: it is AgentFlow's public origin, where a customer's own service may sign tokens too.
    """
    if "mcp_public_id" not in unverified_claims:
        return False
    issuer, token_issuer = settings.AGENT_MCP_PUBLIC_BASE_URL, unverified_claims.get("iss")
    return bool(issuer) and isinstance(token_issuer, str) and issuer_key(token_issuer) == issuer_key(issuer)


def _log_provider_failure(method: Literal["supports", "authenticate"], failure: str) -> None:
    """Name the provider and what went wrong, never the error's text: it can quote the token or its claims."""
    provider_id = settings.AGENTFLOW_MACHINE_AUTH_PROVIDER
    logger.error(
        f"Machine auth provider {provider_id} failed: {method}() {failure}",
        event=f"auth.machine_provider.{method}_failed",
        data={"provider": provider_id, "failure": failure},
        exc_info=False,  # error() would add the active traceback.
    )


async def verify_machine_provider_token(request: Request | None, token: str) -> dict:
    """Verify ``token`` with the selected machine provider and return its checked principal, dumped for the cache."""
    try:
        provider = plugin_registry.get_machine_auth_provider(settings.AGENTFLOW_MACHINE_AUTH_PROVIDER)
        result: object = await provider.authenticate(token=token, headers=dict(request.headers) if request else None)
    except HTTPException:
        raise
    except jwt.InvalidTokenError as exc:
        raise ApiError(401, ErrorCode.MACHINE_TOKEN_INVALID, "Invalid machine token") from exc
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token or its claims
    except Exception as exc:  # noqa: BLE001 - an extension may raise anything
        _log_provider_failure("authenticate", f"raised {type(exc).__name__}")
        raise machine_verification_unavailable() from None
    if result is None:
        raise ApiError(401, ErrorCode.MACHINE_TOKEN_INVALID, "Invalid machine token")
    principal = _validated_principal(result)
    _require_machine_principal(principal)
    return principal.model_dump()


def _validated_principal(result: object) -> AuthPrincipal:
    """Validate the provider's result again: ``model_copy(update=...)`` skips the checks and a subclass adds fields."""
    if isinstance(result, AuthPrincipal):
        try:
            return AuthPrincipal.model_validate(
                result.model_dump(include=set(AuthPrincipal.model_fields), warnings=False)
            )
        # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token or its claims
        except Exception:  # noqa: BLE001, S110 - a subclass's own dump may raise anything; logged and refused below
            pass
    _log_provider_failure("authenticate", f"returned {type(result).__name__}, not a valid AuthPrincipal")
    raise machine_verification_unavailable()


def _require_machine_principal(principal: AuthPrincipal) -> None:
    """Refuse a provider result that is not a machine acting as itself in one tenant."""
    if principal.principal_type not in ("machine", "service"):
        raise ApiError(403, ErrorCode.MACHINE_PRINCIPAL_REQUIRED, "A machine principal is required.")
    try:
        _ = machine_provider_ref(principal).user_id
        _ = (principal.display_name or "").encode()
    except ValueError as exc:  # An empty issuer, or text that has no UTF-8 encoding.
        raise ApiError(
            401, ErrorCode.PRINCIPAL_ID_INVALID, "Invalid machine token: the service identity is invalid."
        ) from exc
    _require_tenant(principal)
    if any(
        principal.claims.get(name) is not None or _extract_delegated_actor_claim(principal.claims, name) is not None
        for name in _ACTOR_CLAIMS
    ):
        raise ApiError(
            403,
            ErrorCode.MACHINE_ACTOR_FORBIDDEN,
            "A machine auth provider's principal acts only as itself: its claims must not name an actor.",
        )
    require_machine_scope(principal.scopes)


def _require_tenant(principal: AuthPrincipal) -> str:
    """The tenant the provider verified, spelled as it returned it: headers must match it exactly."""
    if principal.tenant_name is None:
        raise ApiError(403, ErrorCode.TOKEN_TENANT_MISSING, "Machine principal is missing a verified tenant.")
    try:
        validate_tenant_name(principal.tenant_name)
    except ValueError as exc:
        raise ApiError(403, ErrorCode.TENANT_IDENTITY_INVALID, _INVALID_TENANT) from exc
    return principal.tenant_name


def machine_provider_ref(principal: AuthPrincipal) -> PrincipalRef:
    """The service identity of a provider-verified machine, for the principal and its rate-limit bucket."""
    return PrincipalRef(provider=principal.provider, issuer=principal.issuer, subject=principal.subject, kind="service")


async def build_machine_provider_principal(request: Request, claims: dict) -> AuthenticatedPrincipal:
    """Build the request principal from the ``verify_machine_provider_token`` result."""
    principal = AuthPrincipal.model_validate(claims)
    verified_tenant = _require_tenant(principal)
    require_machine_subject_header(request, principal.subject)
    require_machine_tenant_header(request, verified_tenant)
    tenant_name = _apply_tenant_context(verified_tenant, invalid_detail=_INVALID_TENANT)
    await _apply_tenant_service_tier_context()
    identity = machine_provider_ref(principal)
    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=identity,
            credential_identity=identity,
            tenant_name=tenant_name,
            name=principal.display_name or principal.subject,
            token_scopes=principal.scopes,
            runtime_budget_context=tenant_budget_context(tenant_name),
            # The provider's issuer is authoritative, whatever its claims say.
            token_claims={**principal.claims, "iss": principal.issuer},
        )
    )

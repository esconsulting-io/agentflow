"""Build ``AuthenticatedPrincipal`` objects from verified user, machine and auth-service claims."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException, Request, status
from pydantic import ValidationError

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware.auth.claims import (
    _extract_account_context_claims,
    _extract_auth_service_claim,
    _extract_delegated_actor_claim,
    _extract_machine_token_tenant,
    _extract_token_scopes,
    configured_token_tenant,
    parse_special_keys,
)
from agentflow_core.app.middleware.auth.headers import (
    TENANT_HEADER,
    USER_ID_HEADER,
    _require_unpadded_identity_header,
    read_identity_header,
)
from agentflow_core.app.middleware.auth.tenant import (
    _apply_tenant_context,
    _apply_tenant_service_tier_context,
    _resolve_verified_user_tenant_override,
)
from agentflow_core.app.middleware.auth.trust import (
    TrustedIssuers,
    _verified_issuer,
    credential_provider,
    m2m_trusted_issuers,
    user_principal_issuers,
)
from agentflow_core.app.middleware.auth.verifiers import MACHINE_TOKEN_ON_USER_PATH_DETAIL, _verify_machine_token
from agentflow_core.budget import tenant_budget_context
from agentflow_core.budget.contributed_context import attach_budget_actor, attach_budget_guardrail_identity
from agentflow_core.config.settings import AUTH_CLAIM_KEY, settings
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.database.connection import validate_tenant_name
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.display import extract_standard_profile_name
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal, DelegatedActor, parse_token_use
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import AuthPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef
from agentflow_core.utils.validation import is_exact_str, is_utf8_encodable

logger = get_logger()


AUTH_SERVICE_USER_EXCHANGE_TOKEN_USE = "user_exchange"


def _auth_service_token_use(claims: dict) -> str:
    return str(claims.get("token_use") or "").strip().lower()


def _auth_service_principal_type(claims: dict) -> Literal["user", "machine"]:
    token_use = _auth_service_token_use(claims)
    actor_type = str(claims.get("actor_type") or "").strip().lower()
    declared_type = str(claims.get("principal_type") or "").strip().lower()
    if token_use == "client_credentials":
        if actor_type not in {"", "client", "service"} or declared_type not in {"", "machine", "service"}:
            raise ApiError(
                401,
                ErrorCode.AUTH_SERVICE_CLAIMS_CONFLICT,
                "Auth-service token has contradictory machine principal claims.",
            )
        return "machine"
    if token_use == AUTH_SERVICE_USER_EXCHANGE_TOKEN_USE:
        if actor_type not in {"", "user", "human"} or declared_type not in {"", "user", "human"}:
            raise ApiError(
                401,
                ErrorCode.AUTH_SERVICE_CLAIMS_CONFLICT,
                "Auth-service token has contradictory user principal claims.",
            )
        return "user"
    raise ApiError(401, ErrorCode.TOKEN_USE_UNSUPPORTED, "Auth-service token has unsupported token_use.")


AUTH_SERVICE_PROVIDER = "agentflow-auth"


_UNUSABLE_IDENTITY = "Invalid token: its identity is invalid."


def verified_principal_ref(
    *,
    provider: str,
    issuer: str,
    subject: str,
    kind: Literal["human", "service"],
    invalid_detail: str = _UNUSABLE_IDENTITY,
) -> PrincipalRef:
    """The PrincipalRef of a verified identity, or 401 when it has no principal ID.

    A signature does not make a claim usable: an issuer can be only slashes, and text can have no UTF-8 encoding.
    """
    try:
        identity = PrincipalRef(provider=provider, issuer=issuer, subject=subject, kind=kind)
        _ = identity.user_id
    except ValueError:
        raise ApiError(401, ErrorCode.PRINCIPAL_ID_INVALID, invalid_detail) from None
    return identity


def require_encodable_profile(*values: str | None, invalid_detail: str = _UNUSABLE_IDENTITY) -> None:
    """Refuse a verified name or email without a UTF-8 encoding, which no response or database row could hold."""
    if not all(is_utf8_encodable(value) for value in values if value is not None):
        raise ApiError(401, ErrorCode.PRINCIPAL_ID_INVALID, invalid_detail)


def validated_provider_principal(result: object) -> AuthPrincipal | None:
    """An auth provider's result checked against the contract, or ``None`` when it is not a valid ``AuthPrincipal``.

    An instance is checked too: ``model_copy(update=...)`` skips the checks and a subclass can add fields.
    """
    if not isinstance(result, AuthPrincipal):
        return None
    try:
        return AuthPrincipal.model_validate(result.model_dump(include=set(AuthPrincipal.model_fields), warnings=False))
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote the token or its claims
    except Exception:  # noqa: BLE001 - a subclass's own dump may raise anything; the caller logs and refuses the result
        return None


def _principal_ref(
    *,
    claims: dict,
    provider: str,
    subject: str,
    kind: Literal["human", "service"],
    fallback_issuer: str | None = None,
) -> PrincipalRef:
    return verified_principal_ref(
        provider=provider,
        issuer=_verified_issuer(claims, fallback=fallback_issuer, detail="Verified token is missing issuer."),
        subject=subject,
        kind=kind,
    )


def _deprecated_fallback_issuer() -> str | None:
    """The issuer for an ``iss``-less principal under deprecated trust: AUTH0_ISSUER, else https://AUTH0_DOMAIN."""
    return settings.AUTH0_ISSUER or (
        f"https://{settings.AUTH0_DOMAIN.strip().rstrip('/')}" if settings.AUTH0_DOMAIN else None
    )


def credential_principal_ref(
    *, claims: dict, trusted: TrustedIssuers, subject: str, kind: Literal["human", "service"]
) -> PrincipalRef:
    """The PrincipalRef of a built-in user or machine credential, labelled with its issuer entry's provider.

    Deprecated AUTH0_* trust keeps provider ``auth0`` and the AUTH0_ISSUER/AUTH0_DOMAIN fallback issuer, so existing
    ``afp:v1`` principal IDs do not change.
    """
    return _principal_ref(
        claims=claims,
        provider=credential_provider(trusted, claims),
        subject=subject,
        kind=kind,
        fallback_issuer=_deprecated_fallback_issuer() if trusted.deprecated else None,
    )


def _require_authenticated_principal_id(value: object, *, invalid_detail: str) -> str:
    """Validate an auth-boundary principal ID without repairing it."""
    if not is_exact_str(value):
        raise ApiError(401, ErrorCode.PRINCIPAL_ID_INVALID, invalid_detail)
    return value


def _bind_authenticated_principal(principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    """Bind the one principal object after all verified claims are validated."""
    set_auth_principal(principal)
    return principal


async def _bind_principal_with_budget_identity(
    principal: AuthenticatedPrincipal,
) -> AuthenticatedPrincipal:
    """Bind a principal after resolving the guardrail identity of its budget context.

    Credentials outside the runtime-session flow are seeded with a bare
    tenant-primary budget context. That context still advertises which guardrail
    kinds apply, so a tenant whose policy enables a per-user cap fails closed
    against it: the guardrail cannot be resolved from identity and every provider
    attempt is refused. The identity is bound here, once, from the principal the
    request already authenticated - not deeper down, where enforcement no longer
    has a credential to derive it from.

    Runtime-session credentials are excluded: their context is rehydrated from
    the signed snapshot with its identity already resolved, and re-deriving it
    per request would let a later identity change outrank the sealed one.

    The budget context bounds the length of a principal ID, provider label and name. An identity over a bound gets 401.
    """
    if principal.runtime_budget_context is None:  # every caller seeds one; attaching to None raised AttributeError
        raise RuntimeError("An authenticated principal must carry a budget context before its identity binds")
    actor = to_plugin_auth_principal(principal)
    try:
        budget_context = attach_budget_actor(principal=actor, context=principal.runtime_budget_context)
    except ValidationError:
        raise ApiError(401, ErrorCode.PRINCIPAL_ID_INVALID, _UNUSABLE_IDENTITY) from None
    budget_context = await attach_budget_guardrail_identity(principal=actor, context=budget_context)
    return _bind_authenticated_principal(principal.model_copy(update={"runtime_budget_context": budget_context}))


def require_machine_subject_header(request: Request, subject: str) -> None:
    """The user-id header attests the verified service identity; it never selects an on-behalf-of user."""
    declared_user_header = read_identity_header(request, USER_ID_HEADER)
    if declared_user_header is not None and _require_unpadded_identity_header(declared_user_header) != subject:
        raise ApiError(
            403,
            ErrorCode.MACHINE_SUBJECT_MISMATCH,
            f"{declared_user_header.sent_as} header must match the authenticated machine subject.",
        )


def require_machine_tenant_header(request: Request, token_tenant: str) -> None:
    """The tenant header, when sent, must equal the verified machine tenant exactly."""
    tenant_header = read_identity_header(request, TENANT_HEADER)
    if tenant_header is not None and token_tenant != _require_unpadded_identity_header(tenant_header):
        raise ApiError(
            403,
            ErrorCode.MACHINE_TENANT_MISMATCH,
            f"Machine token tenant claim does not match {tenant_header.sent_as} header.",
        )


async def _get_machine_principal(request: Request, token: str, claims: dict | None = None) -> AuthenticatedPrincipal:
    claims = claims or await _verify_machine_token(token)

    user_id = _require_authenticated_principal_id(
        claims.get("sub"),
        invalid_detail="Invalid machine token: missing authenticated service subject.",
    )
    trusted = m2m_trusted_issuers()
    credential_identity = credential_principal_ref(claims=claims, trusted=trusted, subject=user_id, kind="service")
    client_id = str(claims.get("azp") or claims.get("client_id") or "").strip() or None
    require_machine_subject_header(request, user_id)
    entry = trusted.entry_for(claims.get("iss"))
    token_tenant = configured_token_tenant(
        claims,
        lookup_tenant=_extract_machine_token_tenant(claims),
        entry_tenant_claim=entry.tenant_claim if entry is not None else None,
        machine=True,
    )
    if not token_tenant:
        raise ApiError(403, ErrorCode.TOKEN_TENANT_MISSING, "Machine token is missing required tenant claim.")
    require_machine_tenant_header(request, token_tenant)
    actor_claims = {
        "actor_user_id": _extract_delegated_actor_claim(claims, "actor_user_id"),
        "actor_issuer": _extract_delegated_actor_claim(claims, "actor_issuer"),
        "actor_provider": _extract_delegated_actor_claim(claims, "actor_provider"),
    }
    delegated_actor: DelegatedActor | None = None
    if any(value is not None for value in actor_claims.values()):
        if not all(value is not None for value in actor_claims.values()):
            raise ApiError(
                403, ErrorCode.DELEGATION_CLAIMS_INCOMPLETE, "Machine token includes incomplete delegated actor claims."
            )
        required_delegation_scope = settings.AGENTFLOW_AUTH_M2M_DELEGATION_REQUIRED_SCOPE.strip()
        if not required_delegation_scope:
            raise ApiError(503, ErrorCode.DELEGATION_UNCONFIGURED, "Machine-token delegation is not configured.")
        token_scopes = _extract_token_scopes(claims)
        if required_delegation_scope not in token_scopes:
            raise ApiError(
                403,
                ErrorCode.DELEGATION_SCOPE_REQUIRED,
                f"Machine token is missing required delegation scope: {required_delegation_scope}",
            )
        actor_subject = _require_authenticated_principal_id(
            actor_claims["actor_user_id"],
            invalid_detail="Invalid machine token: actor_user_id must be a non-empty string without padding.",
        )
        actor_issuer = _require_authenticated_principal_id(
            actor_claims["actor_issuer"],
            invalid_detail="Invalid machine token: delegated actors require signed actor_issuer.",
        )
        actor_provider = _require_authenticated_principal_id(
            actor_claims["actor_provider"],
            invalid_detail="Invalid machine token: delegated actors require signed actor_provider.",
        )
        effective_identity = verified_principal_ref(
            provider=actor_provider,
            issuer=actor_issuer,
            subject=actor_subject,
            kind="human",
        )
        delegated_actor = DelegatedActor(identity=effective_identity)
    else:
        effective_identity = credential_identity
    tenant_name = _apply_tenant_context(
        token_tenant,
        invalid_detail="Machine token includes an invalid tenant claim.",
    )

    await _apply_tenant_service_tier_context()

    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=effective_identity,
            credential_identity=credential_identity,
            delegated_actor=delegated_actor,
            email=None,
            tenant_name=tenant_name,
            name=client_id or user_id,
            auth0_client_id=client_id,
            token_scopes=tuple(_extract_token_scopes(claims)),
            token_use=parse_token_use(str(claims.get("token_use") or claims.get("gty") or "").strip()),
            runtime_budget_context=tenant_budget_context(tenant_name),
            token_claims=dict(claims),
        )
    )


async def _build_auth_service_principal(
    claims: dict,
    *,
    allow_machine: bool,
) -> AuthenticatedPrincipal:
    subject = _require_authenticated_principal_id(
        claims.get("sub"),
        invalid_detail="Invalid auth-service token: missing subject",
    )

    principal_type = _auth_service_principal_type(claims)
    if principal_type == "machine" and not allow_machine:
        raise ApiError(403, ErrorCode.MACHINE_TOKEN_FORBIDDEN, MACHINE_TOKEN_ON_USER_PATH_DETAIL)

    tenant_name = _extract_auth_service_claim(claims, "tenant")
    if not tenant_name:
        raise ApiError(403, ErrorCode.TOKEN_TENANT_MISSING, "Auth-service token is missing required tenant claim.")

    actor_user_id = claims.get("actor_user_id")
    credential_identity = _principal_ref(
        claims=claims,
        provider=AUTH_SERVICE_PROVIDER,
        subject=subject,
        kind="service" if principal_type == "machine" or actor_user_id is not None else "human",
        fallback_issuer=settings.AUTH_SERVICE_ISSUER,
    )
    delegated_actor: DelegatedActor | None = None
    if actor_user_id is not None:
        if principal_type != "user":
            raise ApiError(
                403, ErrorCode.MACHINE_ACTOR_FORBIDDEN, "Auth-service machine tokens must not include actor_user_id."
            )
        actor_subject = _require_authenticated_principal_id(
            actor_user_id,
            invalid_detail="Invalid auth-service token: actor_user_id must be a non-empty string without padding.",
        )
        actor_issuer = _require_authenticated_principal_id(
            claims.get("actor_issuer"),
            invalid_detail="Invalid auth-service token: delegated actors require signed actor_issuer.",
        )
        actor_provider = _require_authenticated_principal_id(
            claims.get("actor_provider"),
            invalid_detail="Invalid auth-service token: delegated actors require signed actor_provider.",
        )
        effective_identity = verified_principal_ref(
            provider=actor_provider,
            issuer=actor_issuer,
            subject=actor_subject,
            kind="human",
        )
        delegated_actor = DelegatedActor(identity=effective_identity)
    else:
        effective_identity = credential_identity
    tenant_name = _apply_tenant_context(
        tenant_name,
        invalid_detail="Auth-service token includes an invalid tenant claim.",
    )

    client_id = str(claims.get("azp") or claims.get("client_id") or "").strip() or None
    if principal_type == "user":
        name = extract_standard_profile_name(claims)
    else:
        name = str(claims.get("name") or "").strip() or (client_id if principal_type == "machine" else None) or None
    email = str(claims.get("email") or "").strip() or None
    require_encodable_profile(email, name)
    token_use = parse_token_use(_auth_service_token_use(claims))

    await _apply_tenant_service_tier_context()

    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=effective_identity,
            credential_identity=credential_identity,
            delegated_actor=delegated_actor,
            email=email,
            tenant_name=tenant_name,
            name=name,
            auth0_client_id=client_id,
            token_scopes=tuple(_extract_token_scopes(claims)),
            token_use=token_use,
            **_extract_account_context_claims(claims),
            runtime_budget_context=tenant_budget_context(tenant_name),
            token_claims=dict(claims),
        )
    )


async def build_user_principal(
    claims: dict,
    *,
    raw_token: str,
    request: Request | None = None,
    verified_principal: AuthPrincipal | None = None,
) -> AuthenticatedPrincipal:
    user_info = dict(claims) if verified_principal else parse_special_keys(dict(claims))

    subject = _require_authenticated_principal_id(
        verified_principal.subject if verified_principal else user_info.get("sub"),
        invalid_detail="Invalid token: missing user ID",
    )
    entry_tenant_claim: tuple[str, ...] | None = None
    if verified_principal:
        # A provider-verified principal always carries its issuer (AuthPrincipal requires one).
        identity = _principal_ref(claims=claims, provider=verified_principal.provider, subject=subject, kind="human")
    else:
        trusted = user_principal_issuers()
        identity = credential_principal_ref(claims=claims, trusted=trusted, subject=subject, kind="human")
        entry = trusted.entry_for(claims.get("iss"))
        entry_tenant_claim = entry.tenant_claim if entry is not None else None

    email = verified_principal.email if verified_principal else user_info.get("email")
    email = email.strip() if isinstance(email, str) and email.strip() else None
    # These are the standard OIDC/Auth0 profile claim names. Provider-specific
    # application fields belong in an extension request-profile provider.
    name = verified_principal.display_name if verified_principal else extract_standard_profile_name(user_info)
    require_encodable_profile(email, name)

    # Extract tenant from custom claims (matches core API), or the configured tenant claim and default tenant.
    claim_data = user_info.get(AUTH_CLAIM_KEY, {})
    tenant_name = claim_data.get("tenant") if isinstance(claim_data, dict) else None
    if verified_principal:
        tenant_name = verified_principal.tenant_name
    else:
        tenant_name = configured_token_tenant(
            claims, lookup_tenant=tenant_name, entry_tenant_claim=entry_tenant_claim, machine=False
        )
    if not tenant_name:
        raise ApiError(
            403,
            ErrorCode.TENANT_MAPPING_MISSING,
            "User account is not associated with a tenant. Contact your administrator.",
        )
    try:
        base_tenant_name = validate_tenant_name(str(tenant_name).strip())
    except ValueError as exc:
        logger.warning(
            f"Rejecting invalid tenant claim for subject {subject}",
            event="auth.tenant_claim.invalid",
            data={"subject": subject},
        )
        raise ApiError(
            403,
            ErrorCode.TENANT_MAPPING_INVALID,
            "User account has an invalid tenant mapping. Contact your administrator.",
        ) from exc
    tenant_name = await _resolve_verified_user_tenant_override(
        request=request,
        identity=identity,
        subject=subject,
        base_tenant_name=base_tenant_name,
        email=email,
        name=name,
        claims=user_info,
        raw_token=raw_token,
        verified_principal=verified_principal,
    )
    try:
        tenant_name = _apply_tenant_context(
            tenant_name,
            invalid_detail="User account has an invalid tenant mapping. Contact your administrator.",
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_403_FORBIDDEN:
            logger.warning(
                f"Rejecting invalid tenant claim for subject {subject}",
                event="auth.tenant_claim.invalid",
                data={"subject": subject},
            )
        raise

    await _apply_tenant_service_tier_context()

    return await _bind_principal_with_budget_identity(
        AuthenticatedPrincipal(
            identity=identity,
            credential_identity=identity,
            email=email,
            tenant_name=tenant_name,
            name=name,
            token_scopes=verified_principal.scopes if verified_principal else tuple(_extract_token_scopes(user_info)),
            **_extract_account_context_claims(user_info),
            token_claims=dict(claims),
            runtime_budget_context=tenant_budget_context(tenant_name),
        )
    )

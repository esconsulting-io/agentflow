"""Runtime-session principals: rehydrate the signed policy snapshot and revalidate its scope authority."""

from __future__ import annotations

from typing import Any, Literal
import uuid

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.middleware.auth.claims import _extract_token_scopes
from agentflow_core.app.middleware.auth.principals import (
    _bind_authenticated_principal,
    _require_authenticated_principal_id,
    verified_principal_ref,
)
from agentflow_core.app.middleware.auth.tenant import _apply_tenant_context, _apply_tenant_service_tier_context
from agentflow_core.budget import BudgetContext
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_session_tokens import RUNTIME_SESSION_TOKEN_USE
from agentflow_core.execution.runtime_sessions import (
    RuntimeSessionReplayError,
    load_runtime_snapshot_in_session,
    runtime_principal_key,
)
from agentflow_core.execution.scoped_runtime import runtime_resource_decisions, validate_runtime_effective_config
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.contracts import (
    AuthPrincipal as PluginAuthPrincipal,
    PluginProviderUnavailableError,
    ScopeRef,
    ValidatedScopePathResolver,
)
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from agentflow_core.security.redaction import exception_type_names, redact_text
from agentflow_core.utils.principal_ref import PrincipalRef

logger = get_logger()


async def load_runtime_snapshot(
    *,
    snapshot_id: uuid.UUID,
    principal_key: str,
    session_family: uuid.UUID,
    generation: int,
    context_digest: str,
    tenant_name: str,
    principal_id: str,
    principal_type: str,
    expected_provider: str,
):
    """Load a server-owned runtime snapshot from the selected tenant shard."""

    database = await get_database()
    async with database.async_session_factory() as session:
        return await load_runtime_snapshot_in_session(
            session,
            snapshot_id=snapshot_id,
            principal_key=principal_key,
            session_family=session_family,
            generation=generation,
            context_digest=context_digest,
            tenant_name=tenant_name,
            principal_id=principal_id,
            principal_type=principal_type,
            expected_provider=expected_provider,
        )


async def _validate_runtime_snapshot_scope(
    *,
    runtime_principal: dict[str, Any],
    runtime_provider: str,
    scope_path: list[Any],
) -> None:
    """Revalidate persisted hierarchy authority on every runtime request."""

    # Tenant-level sessions have an explicit empty hierarchy ceiling. There is
    # no selected provider path to validate and no scoped access to widen.
    if not scope_path:
        return

    def required_scope_value(segment: dict[str, Any], key: str) -> str:
        value = segment.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"scope segment {key} is missing or invalid")
        return value

    try:
        refs = tuple(
            ScopeRef(
                provider=required_scope_value(segment, "provider"),
                scope_type=required_scope_value(segment, "scopeType"),
                scope_id=required_scope_value(segment, "scopeId"),
            )
            for segment in scope_path
            if isinstance(segment, dict)
        )
        if len(refs) != len(scope_path) or any(ref.provider != runtime_provider for ref in refs):
            raise ValueError("scope path is incomplete or belongs to another provider")

        configured_provider = str(settings.AGENTFLOW_SCOPE_RESOLVER_PROVIDER or "").strip()
        if configured_provider != runtime_provider:
            raise ValueError("runtime scope provider is no longer configured for scope resolution")

        raw_metadata = runtime_principal.get("metadata")
        metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
        raw_scopes = runtime_principal.get("scopes")
        if not isinstance(raw_scopes, list) or not all(isinstance(scope, str) for scope in raw_scopes):
            raise ValueError("principal scopes are invalid")
        principal = PluginAuthPrincipal.model_validate(
            {
                "provider": runtime_principal.get("provider"),
                "issuer": runtime_principal.get("issuer"),
                "subject": runtime_principal.get("subject"),
                "principal_type": runtime_principal.get("principalType"),
                "tenant_name": runtime_principal.get("tenantName"),
                "tenant_id": runtime_principal.get("tenantId"),
                "user_id": runtime_principal.get("userId"),
                "email": runtime_principal.get("email"),
                "display_name": runtime_principal.get("displayName"),
                "scopes": tuple(raw_scopes),
                "metadata": metadata,
                "public_metadata_keys": tuple(metadata),
                "runtime_metadata_keys": tuple(metadata),
            }
        )
        resolver = plugin_registry.get_scope_resolver(runtime_provider)
        if not isinstance(resolver, ValidatedScopePathResolver):
            raise PluginProviderUnavailableError("Runtime request admission requires a validated scope-path resolver.")
        validated = await resolver.resolve_validated_scope_path(principal=principal, path=refs)
        if tuple(segment.ref for segment in validated.segments) != refs:
            raise ValueError("scope hierarchy changed")
    # The resolver is an extension: its error text can quote a credential, so neither a log nor the chain keeps it.
    except ValueError:
        raise ApiError(
            401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is stale or invalid."
        ) from None
    except (PluginProviderNotFoundError, PluginProviderUnavailableError) as exc:
        logger.error(
            "Runtime scope authority provider is unavailable",
            event="auth.runtime_scope.provider_unavailable",
            data={"provider": runtime_provider, "error_type": exception_type_names(exc)},
            exc_info=False,
        )
        raise ApiError(
            503, ErrorCode.RUNTIME_SCOPE_UNAVAILABLE, "Runtime session scope verification is temporarily unavailable."
        ) from None
    # allow[ERR-5/broad-catch-no-traceback:sensitive-message]: the error text can quote a credential
    except Exception as exc:  # noqa: BLE001 - dependency outages are retryable, never authorization fallbacks
        logger.error(
            "Runtime scope authority verification failed",
            event="auth.runtime_scope.verification_failed",
            data={"provider": runtime_provider, "error_type": exception_type_names(exc)},
            exc_info=False,
        )
        raise ApiError(
            503, ErrorCode.RUNTIME_SCOPE_UNAVAILABLE, "Runtime session scope verification is temporarily unavailable."
        ) from None


async def _build_runtime_session_principal(claims: dict) -> AuthenticatedPrincipal:
    _require_authenticated_principal_id(
        claims.get("sub"),
        invalid_detail="Invalid runtime session token: missing subject",
    )

    tenant_name = str(claims.get("tenant") or "").strip()
    if not tenant_name:
        raise ApiError(403, ErrorCode.RUNTIME_TENANT_MISSING, "Runtime session token is missing required tenant claim.")

    principal_type, identity = _runtime_session_identity(claims)
    tenant_name = _apply_tenant_context(
        tenant_name,
        invalid_detail="Runtime session token includes an invalid tenant claim.",
    )

    runtime_provider_claim = str(claims.get("principal_provider") or "").strip()
    if not runtime_provider_claim:
        raise ApiError(
            401, ErrorCode.RUNTIME_PROVIDER_CLAIM_MISSING, "Runtime session token is missing its principal provider."
        )
    try:
        snapshot_id = uuid.UUID(str(claims.get("snapshot_id")))
        session_family = uuid.UUID(str(claims.get("session_family")))
        generation = int(claims.get("generation") or 0)  # an absent generation fails the check below
        context_digest = str(claims.get("context_digest") or "")
        if generation < 1 or len(context_digest) != 64:
            raise ValueError("invalid generation or digest")
        principal_key = runtime_principal_key(
            provider=identity.provider,
            issuer=identity.issuer,
            subject=identity.subject,
        )
        snapshot = await load_runtime_snapshot(
            snapshot_id=snapshot_id,
            principal_key=principal_key,
            session_family=session_family,
            generation=generation,
            context_digest=context_digest,
            tenant_name=tenant_name,
            principal_id=identity.user_id,
            principal_type=principal_type,
            expected_provider=runtime_provider_claim,
        )
    except (TypeError, ValueError, RuntimeSessionReplayError) as exc:
        raise ApiError(401, ErrorCode.RUNTIME_SESSION_INVALID, "Runtime session is stale or invalid.") from exc
    except Exception as exc:  # noqa: BLE001 - storage outage is not an invalid credential
        logger.error(
            f"Runtime policy snapshot lookup failed: {redact_text(str(exc), max_chars=500)}",
            exc_info=True,
            event="auth.runtime_policy.lookup_failed",
            data={"error": redact_text(str(exc), max_chars=500)},
        )
        raise ApiError(
            503, ErrorCode.RUNTIME_VERIFICATION_UNAVAILABLE, "Runtime session verification is temporarily unavailable."
        ) from exc

    snapshot_document = snapshot.context_document
    runtime_context = snapshot_document.get("runtime")
    if not isinstance(runtime_context, dict):
        raise ApiError(401, ErrorCode.RUNTIME_SESSION_INVALID, "Runtime session is stale or invalid.")
    runtime_principal = runtime_context.get("principal")
    runtime_principal = runtime_principal if isinstance(runtime_principal, dict) else {}

    client_id = snapshot_document.get("clientId", claims.get("client_id"))
    if client_id is not None and (not isinstance(client_id, str) or not client_id or client_id != client_id.strip()):
        raise ApiError(401, ErrorCode.RUNTIME_CLIENT_INVALID, "Runtime session contains an invalid client identity.")

    email = str(snapshot_document.get("email") or runtime_principal.get("email") or "").strip() or None
    # A missing name stays missing: never silently fall back to the email.
    name = str(snapshot_document.get("name") or runtime_principal.get("displayName") or "").strip() or None
    runtime_provider = str(runtime_context.get("provider") or runtime_provider_claim or "").strip() or None
    scope_path = runtime_context.get("scopePath")
    if not isinstance(scope_path, list):
        raise ApiError(401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is stale or invalid.")
    # Empty authority is valid only for an explicitly issued tenant-level user
    # session. A scoped snapshot must never degrade to the unscoped baseline.
    fallback = runtime_context.get("fallback")
    if not scope_path and (
        principal_type == "machine" or not isinstance(fallback, dict) or fallback.get("tenantLevel") is not True
    ):
        raise ApiError(401, ErrorCode.RUNTIME_SCOPE_INVALID, "Runtime session scope authority is stale or invalid.")
    if scope_path:
        detail = runtime_context.get("effectiveConfigDetail")
        if not isinstance(detail, dict) or not isinstance(detail.get("resourceDecisions"), list):
            raise ApiError(
                401, ErrorCode.RUNTIME_SCOPE_POLICY_INVALID, "Runtime session scope policy is missing or invalid."
            )
    await _validate_runtime_snapshot_scope(
        runtime_principal=runtime_principal,
        runtime_provider=runtime_provider or "",
        scope_path=scope_path,
    )
    # The token is opaque, so rehydrate the scope values downstream code reads
    # from token_claims (storage partitioning, prompt catalog identity). They
    # come from the persisted row, which is session-atomic and tamper-proof.
    claims = {
        **claims,
        "provider": runtime_provider,
        "scope_partition": snapshot.canonical_partition_key,
        "scope_partition_enforced": bool(runtime_context.get("scopePartitionEnforced")),
        "scope_path": scope_path,
        "policy_snapshot_id": str(snapshot.snapshot_id),
        "policy_snapshot_revision": str(snapshot.policy_revision),
        "policy_snapshot_digest": snapshot.policy_digest,
    }
    budget_context, effective_config = _runtime_session_policy(runtime_context)

    await _apply_tenant_service_tier_context()

    principal = AuthenticatedPrincipal(
        identity=identity,
        credential_identity=identity,
        email=email,
        tenant_name=tenant_name,
        name=name,
        auth0_client_id=client_id,
        token_scopes=tuple(_extract_token_scopes(claims)),
        token_use=RUNTIME_SESSION_TOKEN_USE,  # the runtime verifier admits only runtime_session tokens
        account_id=str(claims.get("account_id") or runtime_context.get("accountId") or "").strip() or None,
        authorized_account_id=str(claims.get("authorized_account_id") or "").strip() or None,
        parent_account_id=str(claims.get("parent_account_id") or "").strip() or None,
        root_account_id=str(claims.get("root_account_id") or "").strip() or None,
        account_type=str(claims.get("account_type") or "").strip() or None,
        role=str(claims.get("role") or "").strip() or None,
        deployment_env=str(claims.get("deployment_env") or runtime_context.get("provider") or "").strip() or None,
        runtime_provider=runtime_provider,
        runtime_scope_path=tuple(scope_path),
        runtime_effective_config=dict(effective_config),
        runtime_budget_context=budget_context,
        runtime_context=dict(runtime_context),
        token_claims=dict(claims),
    )
    try:
        runtime_resource_decisions(principal)
    except ValueError as exc:
        raise ApiError(
            401, ErrorCode.RUNTIME_SCOPE_POLICY_INVALID, "Runtime session scope policy is missing or invalid."
        ) from exc
    return _bind_authenticated_principal(principal)


def _runtime_session_identity(claims: dict) -> tuple[Literal["user", "machine"], PrincipalRef]:
    session_principal_type = str(claims.get("principal_type") or "").strip().lower()
    if session_principal_type in {"machine", "service"}:
        principal_type: Literal["user", "machine"] = "machine"
    elif session_principal_type in {"user", "human"}:
        principal_type = "user"
    else:
        raise ApiError(
            401, ErrorCode.RUNTIME_PRINCIPAL_UNSUPPORTED, "Runtime session token has unsupported principal_type."
        )

    principal_provider = _require_authenticated_principal_id(
        claims.get("principal_provider"),
        invalid_detail="Invalid runtime session token: missing principal_provider.",
    )
    principal_issuer = _require_authenticated_principal_id(
        claims.get("principal_issuer"),
        invalid_detail="Invalid runtime session token: missing principal_issuer.",
    )
    principal_subject = _require_authenticated_principal_id(
        claims.get("principal_subject"),
        invalid_detail="Invalid runtime session token: missing principal_subject.",
    )
    identity = verified_principal_ref(
        provider=principal_provider,
        issuer=principal_issuer,
        subject=principal_subject,
        kind="service" if principal_type == "machine" else "human",
    )
    declared_user_id = _require_authenticated_principal_id(
        claims.get("user_id"),
        invalid_detail="Invalid runtime session token: user_id must be a non-empty string without padding.",
    )
    if declared_user_id != identity.user_id:
        raise ApiError(
            401,
            ErrorCode.RUNTIME_SUBJECT_MISMATCH,
            "Runtime session token user_id does not match its signed principal identity.",
        )
    return principal_type, identity


def _runtime_session_policy(runtime_context: dict[str, Any]) -> tuple[BudgetContext, dict[str, Any]]:
    raw_budget_context = runtime_context.get("budgetContext")
    if not isinstance(raw_budget_context, dict):
        raise ApiError(
            401, ErrorCode.RUNTIME_POLICY_BUDGET_MISSING, "Runtime policy snapshot is missing its budget context."
        )
    try:
        budget_context = BudgetContext.model_validate(raw_budget_context)
    except ValueError as exc:
        raise ApiError(
            401, ErrorCode.RUNTIME_POLICY_BUDGET_INVALID, "Runtime policy snapshot contains an invalid budget context."
        ) from exc
    effective_config = runtime_context.get("effectiveConfig", {})
    if not isinstance(effective_config, dict):
        raise ApiError(
            401,
            ErrorCode.RUNTIME_CONFIG_INVALID,
            "Invalid runtime session token: effectiveConfig violates the settings contract.",
        )
    try:
        effective_config = validate_runtime_effective_config(effective_config)
    except ValueError as exc:
        raise ApiError(
            401,
            ErrorCode.RUNTIME_CONFIG_INVALID,
            "Invalid runtime session token: effectiveConfig violates the settings contract.",
        ) from exc
    return budget_context, effective_config

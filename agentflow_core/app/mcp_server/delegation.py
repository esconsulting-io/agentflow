"""Current upstream user authority for MCP token issuance and ``ask_agent`` runs.

An ``ask_agent`` turn runs the agent's tools, including tools that call the configured upstream API. In SPA chat
they carry the user's own access token, so the upstream service applies that user's record permissions and records
them as the actor. MCP clients only hold an AgentFlow token bound to one MCP URL, which must never be forwarded. So
each grant keeps the user's upstream refresh token (encrypted, captured at consent for every connection). Token
issuance and every agent run mint a fresh upstream access token and build the principal exactly as a REST request
would. Revoking the grant clears it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import time

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_mcp.grant_service import (
    AgentMcpGrant,
    GrantAuthority,
    GrantAuthorizationError,
    RevokedGrant,
    get_upstream_refresh_token,
    replace_upstream_refresh_token,
)
from agentflow_core.app.endpoints.request_context import set_resolved_request_tool_context
from agentflow_core.app.mcp_server.oauth.config import OAuthServerConfig, load_oauth_server_config
from agentflow_core.app.mcp_server.oauth.upstream import (
    UpstreamDelegationError,
    UpstreamLoginError,
    UpstreamTokens,
    UpstreamUser,
    refresh_upstream_tokens,
    resolve_upstream_user,
    revoke_upstream_refresh_token,
)
from agentflow_core.config.agent_mcp_login import is_agent_mcp_login_issuer
from agentflow_core.config.settings import settings
from agentflow_core.database.connection import set_current_tenant, tenant_write_scope
from agentflow_core.decision_requests.errors import DecisionForbidden
from agentflow_core.decision_requests.models import InboxContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.utils.encryption import get_encryption_service

logger = get_logger()

RECONNECT_MESSAGE = (
    "This connection needs a fresh sign-in. Reconnect the agent in your MCP client "
    "(remove and add it again, or use its re-authenticate option), then retry."
)


def encrypt_upstream_token(token: str) -> str:
    return get_encryption_service().encrypt(token)


def _decrypt_upstream_token(encrypted: str) -> str:
    token = get_encryption_service().decrypt(encrypted).strip()
    if not token:
        raise ValueError("stored upstream token decrypted to an empty value")
    return token


@dataclass(frozen=True, slots=True)
class DelegatedUser:
    principal: AuthenticatedPrincipal
    access_token: str


async def delegated_user(*, grant_id: str, user_id: str, tenant: str) -> DelegatedUser:
    """Mint the grant owner's own upstream token and principal. Raises ``UpstreamDelegationError``.

    The resulting identity must be the grant's user in the grant's tenant; anything else (an account moved tenants,
    a token for someone else) is refused rather than run under a different identity.
    """
    config = load_oauth_server_config()
    started = time.perf_counter()
    tokens = await _refresh_grant_tokens(grant_id, config)

    user = await _verified_grant_user(config, tokens, grant_id=grant_id, user_id=user_id, tenant=tenant)
    logger.info(
        "Minted delegated user token for agent MCP run",
        event="agent_mcp.delegation.minted",
        data={"grant_id": grant_id, "duration_ms": round((time.perf_counter() - started) * 1000, 1)},
    )
    return DelegatedUser(principal=user.principal, access_token=tokens.access_token)


async def revalidate_inbox_answer(ctx: InboxContext) -> InboxContext:
    """A card answer can resume an agent. Confirm the user's authority after the card capability check."""
    if ctx.connection_id is None:
        raise DecisionForbidden()
    try:
        user = await delegated_user(
            grant_id=ctx.connection_id, user_id=ctx.principal.identity.subject, tenant=ctx.tenant
        )
    except UpstreamDelegationError as exc:
        if exc.reconnect:
            raise DecisionForbidden() from exc
        raise
    principal = user.principal.model_copy(update={"raw_token": None})
    if principal.identity != ctx.principal.identity or principal.runtime_budget_context is None:
        raise DecisionForbidden()
    set_resolved_request_tool_context(current_user=principal, credentials=None, is_tenant_admin=False)
    return replace(ctx, principal=principal)


async def _verified_grant_user(
    config: OAuthServerConfig, tokens: UpstreamTokens, *, grant_id: str, user_id: str, tenant: str
) -> UpstreamUser:
    try:
        user = await resolve_upstream_user(config, UpstreamTokens(access_token=tokens.access_token, id_token=None))
    except UpstreamLoginError as exc:
        raise UpstreamDelegationError(exc.description, reconnect=not exc.retryable) from exc
    finally:
        # The principal builder binds the verified user's tenant. A reassigned account must never redirect the
        # caller's remaining grant writes (revocation included) away from the original tenant database.
        set_current_tenant(tenant)
    if user.subject != user_id or user.tenant != tenant:
        logger.warning(
            "Delegated upstream identity does not match the agent MCP grant",
            event="agent_mcp.delegation.identity_mismatch",
            data={"grant_id": grant_id, "tenant_matches": user.tenant == tenant},
        )
        raise UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True)
    return user


async def _refresh_locked_upstream_tokens(
    grant_id: str, config: OAuthServerConfig, *, session: AsyncSession
) -> UpstreamTokens | UpstreamDelegationError:
    encrypted = await get_upstream_refresh_token(
        grant_id, login_issuer=config.upstream.recorded_issuer, session=session
    )
    if encrypted is None:
        return UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True)
    try:
        refresh_token = _decrypt_upstream_token(encrypted)
    except ValueError:
        logger.warning(
            "Stored upstream token for agent MCP grant could not be decrypted",
            event="agent_mcp.delegation.decrypt_failed",
            data={"grant_id": grant_id},
        )
        return UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True)
    try:
        tokens = await refresh_upstream_tokens(config, refresh_token)
    except UpstreamDelegationError as exc:
        if not exc.reconnect:
            raise
        await replace_upstream_refresh_token(grant_id=grant_id, replacement=None, session=session)
        return UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True)
    if tokens.refresh_token is not None and tokens.refresh_token != refresh_token:
        await replace_upstream_refresh_token(
            grant_id=grant_id, replacement=encrypt_upstream_token(tokens.refresh_token), session=session
        )
    return tokens


async def _refresh_grant_tokens(grant_id: str, config: OAuthServerConfig) -> UpstreamTokens:
    # Commit a rotated or permanently rejected credential before reporting the outcome to the caller.
    async with tenant_write_scope(None) as session:
        outcome = await _refresh_locked_upstream_tokens(grant_id, config, session=session)
    if isinstance(outcome, UpstreamDelegationError):
        raise outcome
    return outcome


async def current_grant_permissions(
    grant: AgentMcpGrant, session: AsyncSession, *, config: OAuthServerConfig, tenant: str
) -> GrantAuthority:
    """Revalidate user/session authority before issuing an MCP token, inside its locked grant transaction."""
    try:
        outcome = await _refresh_locked_upstream_tokens(grant.id, config, session=session)
        if isinstance(outcome, UpstreamDelegationError):
            raise outcome
        user = await _verified_grant_user(config, outcome, grant_id=grant.id, user_id=grant.user_id, tenant=tenant)
    except UpstreamDelegationError as exc:
        raise GrantAuthorizationError(exc.description, retryable=not exc.reconnect) from exc
    if grant.resource_kind == "inbox" and user.login_issuer != config.upstream.recorded_issuer:
        raise GrantAuthorizationError(RECONNECT_MESSAGE, retryable=False)
    return GrantAuthority(permissions=user.permissions, login_issuer=user.login_issuer)


async def end_upstream_session(revoked: RevokedGrant | None) -> None:
    """Best effort after a grant is revoked: revoke its upstream refresh token too, at the provider that issued it."""
    if revoked is None or revoked.upstream_refresh_token_encrypted is None:
        return

    try:
        refresh_token = _decrypt_upstream_token(revoked.upstream_refresh_token_encrypted)
    except ValueError:
        return
    if not is_agent_mcp_login_issuer(settings, revoked.login_issuer):
        logger.info(
            "Upstream refresh token deleted but not revoked: the configured identity provider is not known to have "
            "issued it",
            event="agent_mcp.delegation.upstream_revoke_skipped",
            data={"grant_id": revoked.grant_id, "login_issuer": revoked.login_issuer},
        )
        return
    await revoke_upstream_refresh_token(load_oauth_server_config(), refresh_token)

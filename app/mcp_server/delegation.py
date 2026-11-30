"""Current upstream user authority for MCP token issuance and ``ask_agent`` runs.

An ``ask_agent`` turn runs the agent's tools, including tools that call the configured upstream API. In SPA chat
they carry the user's Auth0 access token, so the upstream service applies that user's record permissions and records
them as the actor. MCP clients only hold an AgentFlow token bound to one MCP URL, which must never be forwarded. So
each grant keeps the user's Auth0 refresh token (encrypted, captured at consent for every connection). Token
issuance and every agent run mint a fresh Auth0 access token and build the principal exactly as a REST request
would. Revoking the grant clears it.
"""

from __future__ import annotations

from dataclasses import dataclass
import time

from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp_server.oauth.config import OAuthServerConfig, load_oauth_server_config
from app.mcp_server.oauth.upstream import (
    Auth0Tokens,
    UpstreamDelegationError,
    UpstreamLoginError,
    UpstreamUser,
    refresh_auth0_tokens,
    resolve_upstream_user,
)
from framework.agent_mcp.grant_service import (
    AgentMcpGrant,
    GrantAuthorizationError,
    get_upstream_refresh_token,
    replace_upstream_refresh_token,
)
from framework.database.connection import get_async_session, set_current_tenant
from framework.identity.principal import AuthenticatedPrincipal
from framework.logging.enhanced_logger import get_logger
from framework.utils.encryption import get_encryption_service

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
    tokens = await _refresh_upstream_tokens(grant_id, config)

    user = await _verified_grant_user(config, tokens, grant_id=grant_id, user_id=user_id, tenant=tenant)
    logger.info(
        "Minted delegated user token for agent MCP run",
        event="agent_mcp.delegation.minted",
        data={"grant_id": grant_id, "duration_ms": round((time.perf_counter() - started) * 1000, 1)},
    )
    return DelegatedUser(principal=user.principal, access_token=tokens.access_token)


async def _verified_grant_user(
    config: OAuthServerConfig, tokens: Auth0Tokens, *, grant_id: str, user_id: str, tenant: str
) -> UpstreamUser:
    try:
        user = await resolve_upstream_user(config, Auth0Tokens(access_token=tokens.access_token, id_token=None))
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
) -> Auth0Tokens | UpstreamDelegationError:
    encrypted = await get_upstream_refresh_token(grant_id, session=session)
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
        tokens = await refresh_auth0_tokens(config, refresh_token)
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


async def _refresh_upstream_tokens(grant_id: str, config: OAuthServerConfig) -> Auth0Tokens:
    # Commit a rotated or permanently rejected credential before reporting the outcome to the caller.
    async with get_async_session() as session, session.begin():
        outcome = await _refresh_locked_upstream_tokens(grant_id, config, session=session)
    if isinstance(outcome, UpstreamDelegationError):
        raise outcome
    return outcome


async def current_grant_permissions(
    grant: AgentMcpGrant, session: AsyncSession, *, config: OAuthServerConfig, tenant: str
) -> tuple[str, ...]:
    """Revalidate user/session authority before issuing an MCP token, inside its locked grant transaction."""
    try:
        outcome = await _refresh_locked_upstream_tokens(grant.id, config, session=session)
        if isinstance(outcome, UpstreamDelegationError):
            raise outcome
        user = await _verified_grant_user(config, outcome, grant_id=grant.id, user_id=grant.user_id, tenant=tenant)
    except UpstreamDelegationError as exc:
        raise GrantAuthorizationError(exc.description, retryable=not exc.reconnect) from exc
    return user.permissions


async def end_upstream_session(encrypted: str | None) -> None:
    """Best effort after a grant is revoked: revoke its Auth0 refresh token too."""
    if encrypted is None:
        return
    from app.mcp_server.oauth.upstream import revoke_auth0_refresh_token

    try:
        refresh_token = _decrypt_upstream_token(encrypted)
    except ValueError:
        return
    await revoke_auth0_refresh_token(load_oauth_server_config(), refresh_token)

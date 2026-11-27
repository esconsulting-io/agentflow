"""The signed-in user's own Syncly API credential for ``ask_agent`` runs.

An ``ask_agent`` turn runs the agent's tools, and Syncly tools call the Syncly API. In SPA chat they carry the user's
Auth0 access token, so Syncly applies that user's record permissions and records them as the actor. MCP clients only
hold an AgentFlow token bound to one MCP URL, which must never be forwarded. So each grant keeps the user's Auth0
refresh token (encrypted, captured at consent when the exposure allowed ``ask_agent``), and every run mints a fresh
Auth0 access token from it and builds the principal exactly as a REST request would. Revoking the grant clears it.
"""

from __future__ import annotations

from dataclasses import dataclass
import time

from app.mcp_server.oauth.config import load_oauth_server_config
from app.mcp_server.oauth.upstream import (
    Auth0Tokens,
    UpstreamDelegationError,
    UpstreamLoginError,
    refresh_auth0_tokens,
    resolve_upstream_user,
)
from framework.agent_mcp.grant_service import get_upstream_refresh_token, replace_upstream_refresh_token
from framework.identity.principal import AuthenticatedPrincipal
from framework.logging.enhanced_logger import get_logger
from framework.utils.encryption import get_encryption_service

logger = get_logger()

RECONNECT_MESSAGE = (
    "Running this agent needs a fresh Syncly sign-in for this connection. Reconnect the agent in your MCP client "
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
    """Mint the grant owner's own Syncly token and principal. Raises ``UpstreamDelegationError``.

    The resulting identity must be the grant's user in the grant's tenant; anything else (an account moved tenants,
    a token for someone else) is refused rather than run under a different identity.
    """
    encrypted = await get_upstream_refresh_token(grant_id)
    if encrypted is None:
        raise UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True)
    try:
        refresh_token = _decrypt_upstream_token(encrypted)
    except ValueError as exc:
        logger.warning(
            "Stored upstream token for agent MCP grant could not be decrypted",
            event="agent_mcp.delegation.decrypt_failed",
            data={"grant_id": grant_id},
        )
        raise UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True) from exc

    config = load_oauth_server_config()
    started = time.perf_counter()
    try:
        tokens = await refresh_auth0_tokens(config, refresh_token)
    except UpstreamDelegationError as exc:
        if exc.reconnect:
            # Auth0 rejected it for good; drop it so later calls fail fast instead of retrying a dead session.
            await replace_upstream_refresh_token(grant_id=grant_id, expected=encrypted, replacement=None)
            raise UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True) from exc
        raise
    if tokens.refresh_token is not None and tokens.refresh_token != refresh_token:
        # Auth0 refresh-token rotation: the old one is now spent, so persist the replacement before using the token.
        await replace_upstream_refresh_token(
            grant_id=grant_id, expected=encrypted, replacement=encrypt_upstream_token(tokens.refresh_token)
        )

    try:
        user = await resolve_upstream_user(config, Auth0Tokens(access_token=tokens.access_token, id_token=None))
    except UpstreamLoginError as exc:
        raise UpstreamDelegationError(exc.description, reconnect=True) from exc
    if user.subject != user_id or user.tenant != tenant:
        logger.warning(
            "Delegated Syncly identity does not match the agent MCP grant",
            event="agent_mcp.delegation.identity_mismatch",
            data={"grant_id": grant_id, "tenant_matches": user.tenant == tenant},
        )
        raise UpstreamDelegationError(RECONNECT_MESSAGE, reconnect=True)
    logger.info(
        "Minted delegated Syncly token for agent MCP run",
        event="agent_mcp.delegation.minted",
        data={"grant_id": grant_id, "duration_ms": round((time.perf_counter() - started) * 1000, 1)},
    )
    return DelegatedUser(principal=user.principal, access_token=tokens.access_token)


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

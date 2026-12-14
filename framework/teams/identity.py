"""Resolve the signed-in user's verified email when an access token omits it."""

from urllib.parse import urlsplit
from uuid import UUID

import httpx

from framework.domain_errors import DomainOperationError
from framework.identity.principal import AuthenticatedPrincipal
from framework.utils.http_client import create_http_client
from framework.utils.principal_ref import TEAMS_BOT_PROVIDER, PrincipalRef


async def current_user_email(principal: AuthenticatedPrincipal, bearer: str | None) -> str:
    if principal.email and principal.token_claims.get("email_verified") is True:
        return principal.email
    identity = principal.credential_identity or principal.identity
    issuer = urlsplit(identity.issuer)
    if (
        identity != principal.identity
        or identity.provider != "auth0"
        or bearer is None
        or issuer.scheme != "https"
        or not issuer.hostname
        or issuer.username
        or issuer.password
        or issuer.query
        or issuer.fragment
    ):
        raise DomainOperationError("conflict", "Your identity provider must supply a verified email to connect Teams.")
    try:
        async with create_http_client(timeout=10, follow_redirects=False) as client:
            response = await client.get(
                f"{identity.issuer.rstrip('/')}/userinfo",
                headers={"Authorization": f"Bearer {bearer}"},
            )
            response.raise_for_status()
            profile = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise DomainOperationError(
            "unavailable", "Your account email could not be verified. Please try connecting again."
        ) from exc
    if (
        not isinstance(profile, dict)
        or profile.get("sub") != identity.subject
        or profile.get("email_verified") is not True
        or not isinstance(profile.get("email"), str)
        or not profile["email"].strip()
    ):
        raise DomainOperationError("conflict", "Your identity provider did not return a matching verified email.")
    return profile["email"]


def teams_bot_identity(tenant_id: str, bot_id: UUID) -> PrincipalRef:
    return PrincipalRef(
        provider=TEAMS_BOT_PROVIDER,
        issuer=f"agentflow://teams-bots/{tenant_id}",
        subject=str(bot_id),
        kind="service",
    )


def teams_member_identity(tenant_id: UUID, member_id: UUID) -> PrincipalRef:
    return PrincipalRef(
        provider="teams",
        issuer=f"https://login.microsoftonline.com/{tenant_id}",
        subject=str(member_id),
        kind="human",
    )

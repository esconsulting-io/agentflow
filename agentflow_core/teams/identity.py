"""Resolve the signed-in user's verified email when an access token omits it."""

import ipaddress
from uuid import UUID

import httpx

from agentflow_core.config.auth_static import static_key_issuer
from agentflow_core.config.settings import settings
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.security.public_http import public_http_transport
from agentflow_core.security.url_safety import UnsafeUrlError, is_public_ip, parse_http_url
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.principal_ref import TEAMS_BOT_PROVIDER, PrincipalRef

USERINFO_TIMEOUT_SECONDS = 10


def _userinfo_url(principal: AuthenticatedPrincipal, bearer: str | None) -> str | None:
    """The issuer's OIDC ``/userinfo`` URL when the bearer is this human's own token for a public HTTPS issuer.

    Any verified human principal qualifies, whichever auth provider admitted it. Delegated, machine and runtime-session
    principals never qualify: their bearer is not the user's own identity-provider token. Nor do static-key users: their
    issuer is only a name, so its host may belong to someone else.
    """
    identity = principal.identity
    if (
        bearer is None
        or principal.delegated_actor is not None
        or principal.credential_identity not in (None, identity)
        or principal.is_runtime_session
        or identity.kind != "human"
    ):
        return None
    static = static_key_issuer(settings)
    if static is not None and static.issued(identity.issuer):
        return None
    try:
        issuer = parse_http_url(identity.issuer)
    except UnsafeUrlError:
        return None
    if issuer.scheme != "https" or issuer.params or issuer.query or issuer.fragment:
        return None
    try:
        ipaddress.ip_address(issuer.hostname or "")
    except ValueError:
        pass
    else:
        if not is_public_ip(issuer.hostname or ""):
            return None
    return f"{identity.issuer.rstrip('/')}/userinfo"


async def current_user_email(principal: AuthenticatedPrincipal, bearer: str | None) -> str:
    if principal.email and principal.token_claims.get("email_verified") is True:
        return principal.email
    url = _userinfo_url(principal, bearer)
    if url is None:
        raise DomainOperationError("conflict", "Your identity provider must supply a verified email to connect Teams.")
    try:
        # The public-network transport vets every resolved address before connecting, so the bearer never reaches a
        # loopback, private or link-local host even when the issuer's DNS points there.
        async with create_http_client(
            timeout=USERINFO_TIMEOUT_SECONDS,
            follow_redirects=False,
            transport=public_http_transport(),
            trust_env=False,
        ) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {bearer}"})
            response.raise_for_status()
            profile = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise DomainOperationError(
            "unavailable", "Your account email could not be verified. Please try connecting again."
        ) from exc
    if (
        not isinstance(profile, dict)
        or profile.get("sub") != principal.identity.subject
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

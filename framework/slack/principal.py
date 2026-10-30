"""Resolve the authenticated identity represented by an administrator-managed Slack link."""

from config.settings import settings
from framework.identity.principal import PrincipalRef


def linked_user_principal_id(subject: str) -> str:
    issuer = settings.AUTH0_ISSUER or (
        f"https://{settings.AUTH0_DOMAIN.strip().rstrip('/')}" if settings.AUTH0_DOMAIN else None
    )
    if issuer is None:
        raise RuntimeError("Slack linked-user attribution requires AUTH0_ISSUER or AUTH0_DOMAIN")
    return PrincipalRef(provider="auth0", issuer=issuer, subject=subject, kind="human").user_id

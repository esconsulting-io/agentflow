"""Eligibility for individual caps within the shared tenant funder."""

from uuid import UUID

from framework.identity.principal import parse_canonical_principal_id
from framework.slack.identity import SLACK_BOT_PROVIDER

TEAMS_BOT_PROVIDER = "teams-bot"
BOT_ISSUERS = {SLACK_BOT_PROVIDER: "slack-bots", TEAMS_BOT_PROVIDER: "teams-bots"}
BOT_PRINCIPAL_SQL_PATTERNS = ["afp:v1:service:c2xhY2stYm90:%", "afp:v1:service:dGVhbXMtYm90:%"]


def is_chat_bot_principal(
    principal_id: str | None, *, tenant_id: str | None = None, provider: str | None = None
) -> bool:
    if principal_id is None or not principal_id.startswith("afp:v1:service:"):
        return False
    identity = parse_canonical_principal_id(principal_id)
    namespace = BOT_ISSUERS.get(identity.provider)
    if namespace is None or (provider is not None and identity.provider != provider):
        return False
    prefix = f"agentflow://{namespace}/"
    issuer_tenant = identity.issuer.removeprefix(prefix)
    if not identity.issuer.startswith(prefix) or not issuer_tenant or "/" in issuer_tenant:
        return False
    if tenant_id is not None and issuer_tenant != tenant_id:
        return False
    try:
        return str(UUID(identity.subject)) == identity.subject
    except ValueError:
        return False


def is_slack_bot_principal(principal_id: str | None) -> bool:
    return is_chat_bot_principal(principal_id, provider=SLACK_BOT_PROVIDER)


def has_individual_budget(principal_type: str, principal_id: str | None) -> bool:
    return principal_type == "human" or (principal_type == "service" and is_chat_bot_principal(principal_id))

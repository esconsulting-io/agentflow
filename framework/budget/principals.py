"""Eligibility for individual caps within the shared tenant funder."""

import uuid

from framework.identity.principal import parse_canonical_principal_id
from framework.slack.identity import SLACK_BOT_PROVIDER

SLACK_BOT_PRINCIPAL_SQL_PATTERN = "afp:v1:service:c2xhY2stYm90:%"


def is_slack_bot_principal(principal_id: str | None) -> bool:
    if principal_id is None or not principal_id.startswith("afp:v1:service:"):
        return False
    identity = parse_canonical_principal_id(principal_id)
    if identity.provider != SLACK_BOT_PROVIDER or not identity.issuer.startswith("agentflow://slack-bots/"):
        return False
    return str(uuid.UUID(identity.subject)) == identity.subject


def has_individual_budget(principal_type: str, principal_id: str | None) -> bool:
    return principal_type == "human" or (principal_type == "service" and is_slack_bot_principal(principal_id))

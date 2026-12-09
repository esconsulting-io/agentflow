"""Canonical identities established by a verified Slack installation and event."""

import re
import uuid

from framework.identity.principal import PrincipalRef
from framework.utils.validation import is_exact_str

SLACK_BOT_PROVIDER = "slack-bot"


def slack_member_identity(team_id: str, user_id: str) -> PrincipalRef:
    if re.fullmatch(r"T[A-Z0-9]{1,63}", team_id) is None:
        raise ValueError("Invalid Slack workspace ID")
    if re.fullmatch(r"[UW][A-Z0-9]{1,63}", user_id) is None:
        raise ValueError("Invalid Slack member ID")
    return PrincipalRef(
        provider="slack", issuer=f"https://slack.com/workspaces/{team_id}", subject=user_id, kind="human"
    )


def slack_bot_identity(tenant_id: str, bot_id: uuid.UUID) -> PrincipalRef:
    if not is_exact_str(tenant_id) or "/" in tenant_id:
        raise ValueError("Invalid Slack bot tenant")
    return PrincipalRef(
        provider=SLACK_BOT_PROVIDER,
        issuer=f"agentflow://slack-bots/{tenant_id}",
        subject=str(bot_id),
        kind="service",
    )

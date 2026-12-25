"""Eligibility for individual caps within the shared tenant funder."""

from agentflow_core.utils.principal_ref import is_chat_bot_principal

BOT_PRINCIPAL_SQL_PATTERNS = ["afp:v1:service:c2xhY2stYm90:%", "afp:v1:service:dGVhbXMtYm90:%"]


def has_individual_budget(principal_type: str, principal_id: str | None) -> bool:
    return principal_type == "human" or (principal_type == "service" and is_chat_bot_principal(principal_id))

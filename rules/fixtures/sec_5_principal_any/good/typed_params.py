# path: agentflow_core/services/example.py
from typing import Any

from agentflow_core.identity.principal import AuthenticatedPrincipal


def merge(settings: dict[str, Any], principal: AuthenticatedPrincipal | None) -> dict[str, Any]:
    return settings


def describe(value: Any, current_user: AuthenticatedPrincipal) -> str:
    return f"{current_user.user_id}: {value}"


class Context:
    current_user: AuthenticatedPrincipal | None = None

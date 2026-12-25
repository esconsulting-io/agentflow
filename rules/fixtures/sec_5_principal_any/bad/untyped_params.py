# path: agentflow_core/services/example.py
from typing import Any, Optional


def merge(settings: dict, principal: Any) -> dict:  # expect: SEC-5/principal-any
    return settings


async def load(*, current_user: object | None = None) -> None:  # expect: SEC-5/principal-any
    return None


def resolve(auth_principal: Optional[Any]) -> None:  # expect: SEC-5/principal-any
    return None


class Context:
    current_user: "Any | None" = None  # expect: SEC-5/principal-any

"""Middleware components for AgentFlow."""

from typing import TYPE_CHECKING, Any

from agentflow_core.identity.principal import AuthenticatedPrincipal

if TYPE_CHECKING:
    from agentflow_core.app.middleware.auth.dependencies import (
        get_current_principal,
        get_current_user,
        get_optional_user,
    )

_AUTH_EXPORTS = frozenset({"get_current_principal", "get_current_user", "get_optional_user"})


def __getattr__(name: str) -> Any:
    if name in _AUTH_EXPORTS:
        from agentflow_core.app.middleware.auth import (  # noqa: PLC0415  # LAYER-1[public-export]: every middleware submodule imports this package, so its auth exports must not import them at package import time (a LAYER-2 cycle)
            dependencies,
        )

        return getattr(dependencies, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "get_current_principal",
    "get_current_user",
    "get_optional_user",
    "AuthenticatedPrincipal",
]

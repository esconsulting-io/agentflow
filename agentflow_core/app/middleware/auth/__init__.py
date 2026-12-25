"""Bearer-token authentication for AgentFlow Core: the FastAPI dependencies every protected route uses.

The package verifies each credential once with the verifier for its family and builds one ``AuthenticatedPrincipal``:

- ``routing``: picks the verifier for a token and caches the verified result on the request.
- ``trust`` / ``verifiers``: trusted issuers, JWKS signing keys and signature checks per token family.
- ``static_keys``: user tokens signed with a configured secret or public key, verified without a JWKS.
- ``claims``: the configured claim namespace and key, scopes, tenant and account claims.
- ``principals`` / ``runtime_session``: principals for user, machine, auth-service and runtime-session credentials.
- ``tenant``: tenant binding and provider-verified tenant mapping.
- ``headers``: ``x-agentflow-*`` identity headers and selected-scope headers.
- ``dependencies``: the FastAPI dependencies below and the rate limiter's pre-auth helpers.

Extensions import these dependencies from ``app.extension_api``.
"""

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agentflow_core.app.middleware.auth.dependencies import (
        get_current_principal,
        get_current_user,
        get_optional_user,
        security,
    )

_DEPENDENCY_EXPORTS = frozenset({"get_current_principal", "get_current_user", "get_optional_user", "security"})


def __getattr__(name: str) -> Any:
    if name in _DEPENDENCY_EXPORTS:
        from agentflow_core.app.middleware.auth import (  # noqa: PLC0415  # LAYER-1[public-export]: the package's submodules import each other, so its exports must not import them at package import time (a LAYER-2 cycle)
            dependencies,
        )

        return getattr(dependencies, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["get_current_principal", "get_current_user", "get_optional_user", "security"]

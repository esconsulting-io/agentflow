"""Validated mounting for trusted install-time extension API routers."""

from __future__ import annotations

from collections.abc import Callable, Collection
from dataclasses import dataclass
import re
from typing import Any

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from starlette.routing import Route

from agentflow_core.extensions.contributions import (
    ExtensionApiRouterContribution,
    ExtensionApiRouterMount,
    ExtensionContributionError,
    ExtensionContributionRegistry,
    extension_contribution_registry,
)
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

_API_V1_PREFIX = "/api/v1"
_PATH_PARAMETER_RE = re.compile(r"\{[^/{}]+\}")
_MOUNT_STATE_KEY = "_agentflow_extension_api_router_mounts"
_CORE_RESERVED_PREFIXES = ("/internal",)


@dataclass(frozen=True, order=True, slots=True)
class _HttpRouteContract:
    method: str
    collision_path: str


def _collision_path(path: str) -> str:
    """Make parameter-name-only route differences collide conservatively."""
    return _PATH_PARAMETER_RE.sub("{}", path)


def _effective_path(contribution: ExtensionApiRouterContribution, route: APIRoute) -> str:
    path = route.path
    if contribution.mount is ExtensionApiRouterMount.API_V1:
        if path == _API_V1_PREFIX or path.startswith(f"{_API_V1_PREFIX}/"):
            raise ExtensionContributionError(
                f"extension API router {contribution.router_id!r} uses API_V1 but route {path!r} "
                "already includes /api/v1"
            )
        return f"{_API_V1_PREFIX}{path}"
    if path == _API_V1_PREFIX or path.startswith(f"{_API_V1_PREFIX}/"):
        raise ExtensionContributionError(
            f"extension API router {contribution.router_id!r} must use API_V1 for route {path!r}"
        )
    for reserved in _CORE_RESERVED_PREFIXES:
        if path == reserved or path.startswith(f"{reserved}/"):
            raise ExtensionContributionError(
                f"extension API router {contribution.router_id!r} route {path!r} uses {reserved}/*, which Core reserves"
            )
    return path


def _verifies_principal(dependant: Dependant, principal_dependencies: Collection[Callable[..., Any]]) -> bool:
    return dependant.call in principal_dependencies or any(
        _verifies_principal(child, principal_dependencies) for child in dependant.dependencies
    )


def _check_authentication(
    contribution: ExtensionApiRouterContribution, principal_dependencies: Collection[Callable[..., Any]]
) -> list[tuple[str, str, str]]:
    """Reject routes without a principal dependency unless listed as public; return the public ones (SEC-2)."""
    declared = contribution.public_route_reasons()
    public: list[tuple[str, str, str]] = []
    for route in contribution.router.routes:
        if not isinstance(route, APIRoute):
            continue
        authenticated = _verifies_principal(route.dependant, principal_dependencies)
        for method in sorted(route.methods or ()):
            reason = declared.pop((method, route.path), None)
            if authenticated:
                if reason is not None:
                    raise ExtensionContributionError(
                        f"extension API router {contribution.router_id!r} lists {method} {route.path} as public, "
                        "but the route already verifies a principal; remove it from public_routes"
                    )
                continue
            if reason is None:
                raise ExtensionContributionError(
                    f"extension API router {contribution.router_id!r} route {method} {route.path} has no principal "
                    "dependency. Add Depends(get_current_principal) or Depends(get_current_user) from "
                    "app.extension_api, or list it in public_routes with the reason it needs no AgentFlow principal"
                )
            public.append((method, route.path, reason))
    if declared:
        stale = ", ".join(f"{method} {path}" for method, path in sorted(declared))
        raise ExtensionContributionError(
            f"extension API router {contribution.router_id!r} lists public routes it does not serve: {stale}"
        )
    return public


def _route_contracts(
    contribution: ExtensionApiRouterContribution,
) -> tuple[tuple[_HttpRouteContract, str], ...]:
    contracts: list[tuple[_HttpRouteContract, str]] = []
    for route in contribution.router.routes:
        if not isinstance(route, APIRoute):
            raise ExtensionContributionError(
                f"extension API router {contribution.router_id!r} may contain only FastAPI HTTP routes"
            )
        if not route.methods:
            raise ExtensionContributionError(
                f"extension API router {contribution.router_id!r} route {route.path!r} declares no HTTP methods"
            )
        effective_path = _effective_path(contribution, route)
        for method in sorted(route.methods):
            contract = _HttpRouteContract(method=method, collision_path=_collision_path(effective_path))
            contracts.append((contract, f"{method} {effective_path}"))
    if not contracts:
        raise ExtensionContributionError(f"extension API router {contribution.router_id!r} has no HTTP routes")
    return tuple(contracts)


def _existing_route_contracts(app: FastAPI) -> dict[_HttpRouteContract, str]:
    contracts: dict[_HttpRouteContract, str] = {}
    for route in app.routes:
        if not isinstance(route, Route) or not route.methods:
            continue
        for method in sorted(route.methods):
            contract = _HttpRouteContract(method=method, collision_path=_collision_path(route.path))
            contracts.setdefault(contract, f"{method} {route.path}")
    return contracts


def mount_extension_api_routers(
    app: FastAPI,
    *,
    principal_dependencies: Collection[Callable[..., Any]],
    registry: ExtensionContributionRegistry = extension_contribution_registry,
) -> None:
    """Validate and mount configured extension routers exactly once per app.

    ``principal_dependencies`` are the host's authentication dependencies. Every extension route must depend on
    one of them unless its registration lists it in ``public_routes`` with a reason.
    """
    if not principal_dependencies:
        raise ExtensionContributionError("mounting extension API routers requires the host's principal dependencies")
    contributions = registry.api_routers()
    mount_signature = tuple((item.router_id, item.mount.value) for item in contributions)
    mounted_signature = getattr(app.state, _MOUNT_STATE_KEY, None)
    if mounted_signature is not None:
        if mounted_signature != mount_signature:
            raise ExtensionContributionError("extension API router contributions changed after application mounting")
        return

    contracts = _existing_route_contracts(app)
    public_routes: list[tuple[str, str, str, str]] = []
    for contribution in contributions:
        for contract, display_contract in _route_contracts(contribution):
            existing = contracts.get(contract)
            if existing is not None:
                raise ExtensionContributionError(
                    f"extension API router {contribution.router_id!r} route {display_contract} collides with {existing}"
                )
            contracts[contract] = display_contract
        prefix = _API_V1_PREFIX if contribution.mount is ExtensionApiRouterMount.API_V1 else ""
        public_routes.extend(
            (contribution.router_id, method, f"{prefix}{path}", reason)
            for method, path, reason in _check_authentication(contribution, principal_dependencies)
        )

    for router_id, method, path, reason in public_routes:
        logger.info(
            f"Extension route {method} {path} ({router_id}) is public: {reason}",
            event="extension_api_router.public_route",
            data={"router_id": router_id, "method": method, "path": path, "reason": reason},
        )

    for contribution in contributions:
        prefix = _API_V1_PREFIX if contribution.mount is ExtensionApiRouterMount.API_V1 else ""
        app.include_router(contribution.router, prefix=prefix)

    app.openapi_schema = None
    setattr(app.state, _MOUNT_STATE_KEY, mount_signature)


__all__ = ["mount_extension_api_routers"]

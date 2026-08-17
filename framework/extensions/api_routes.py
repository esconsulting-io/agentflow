"""Validated mounting for trusted install-time extension API routers."""

from __future__ import annotations

from dataclasses import dataclass
import re

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Route

from framework.extensions.contributions import (
    ExtensionApiRouterContribution,
    ExtensionApiRouterMount,
    ExtensionContributionError,
    ExtensionContributionRegistry,
    extension_contribution_registry,
)

_API_V1_PREFIX = "/api/v1"
_PATH_PARAMETER_RE = re.compile(r"\{[^/{}]+\}")
_MOUNT_STATE_KEY = "_agentflow_extension_api_router_mounts"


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
    return path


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
    registry: ExtensionContributionRegistry = extension_contribution_registry,
) -> None:
    """Validate and mount configured extension routers exactly once per app."""
    contributions = registry.api_routers()
    mount_signature = tuple((item.router_id, item.mount.value) for item in contributions)
    mounted_signature = getattr(app.state, _MOUNT_STATE_KEY, None)
    if mounted_signature is not None:
        if mounted_signature != mount_signature:
            raise ExtensionContributionError("extension API router contributions changed after application mounting")
        return

    contracts = _existing_route_contracts(app)
    for contribution in contributions:
        for contract, display_contract in _route_contracts(contribution):
            existing = contracts.get(contract)
            if existing is not None:
                raise ExtensionContributionError(
                    f"extension API router {contribution.router_id!r} route {display_contract} collides with {existing}"
                )
            contracts[contract] = display_contract

    for contribution in contributions:
        prefix = _API_V1_PREFIX if contribution.mount is ExtensionApiRouterMount.API_V1 else ""
        app.include_router(contribution.router, prefix=prefix)

    app.openapi_schema = None
    setattr(app.state, _MOUNT_STATE_KEY, mount_signature)


__all__ = ["mount_extension_api_routers"]

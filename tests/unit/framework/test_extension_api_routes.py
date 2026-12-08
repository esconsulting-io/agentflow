from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict
import pytest

from framework.extensions.api_routes import mount_extension_api_routers
from framework.extensions.contributions import (
    ExtensionApiRouterMount,
    ExtensionContributionError,
    ExtensionContributionRegistry,
    extension_contribution_registry,
)


class _AccountResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str


def _principal() -> str:
    """Stands in for the host's principal dependency (get_current_principal/get_current_user)."""
    return "user-1"


_PRINCIPALS = (_principal,)
_AUTHENTICATED = [Depends(_principal)]


def _app() -> FastAPI:
    return FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def test_extension_api_routers_mount_at_explicit_namespaces_and_refresh_openapi() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    v1_router = APIRouter(dependencies=_AUTHENTICATED, prefix="/customer", tags=["customer"])
    fixed_router = APIRouter(dependencies=_AUTHENTICATED, tags=["customer-callback"])

    @v1_router.get("/accounts/{account_id}", response_model=_AccountResponse)
    async def get_account(account_id: str) -> _AccountResponse:
        return _AccountResponse(account_id=account_id)

    @fixed_router.post("/customer-callbacks/events", status_code=204)
    async def receive_event() -> None:
        return None

    registry.register_api_router("customer.v1", v1_router, mount=ExtensionApiRouterMount.API_V1)
    registry.register_api_router("customer.callback", fixed_router, mount=ExtensionApiRouterMount.FIXED_PATH)

    assert "/api/v1/customer/accounts/{account_id}" not in app.openapi()["paths"]

    mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)
    schema = app.openapi()

    assert schema["paths"]["/api/v1/customer/accounts/{account_id}"]["get"]["tags"] == ["customer"]
    assert schema["paths"]["/customer-callbacks/events"]["post"]["responses"]["204"]["description"]
    assert "/api/v1/customer-callbacks/events" not in schema["paths"]
    assert "_AccountResponse" in schema["components"]["schemas"]

    with TestClient(app) as client:
        response = client.get("/api/v1/customer/accounts/acct-123")
    assert response.status_code == 200
    assert response.json() == {"account_id": "acct-123"}


def test_extension_api_router_mounting_is_deterministic_and_idempotent() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    alpha_router = APIRouter(dependencies=_AUTHENTICATED)
    zeta_router = APIRouter(dependencies=_AUTHENTICATED)

    @alpha_router.get("/alpha")
    async def alpha() -> dict[str, str]:
        return {"route": "alpha"}

    @zeta_router.get("/zeta")
    async def zeta() -> dict[str, str]:
        return {"route": "zeta"}

    registry.register_api_router("zeta", zeta_router, mount=ExtensionApiRouterMount.API_V1)
    registry.register_api_router("alpha", alpha_router, mount=ExtensionApiRouterMount.API_V1)

    mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)
    mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)

    extension_paths = [route.path for route in app.routes if route.path.startswith("/api/v1/")]
    assert extension_paths == ["/api/v1/alpha", "/api/v1/zeta"]


def test_extension_api_router_rejects_parameter_shape_collision_before_mounting() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    extension_router = APIRouter(dependencies=_AUTHENTICATED, prefix="/accounts")

    @app.get("/api/v1/accounts/{account_id}")
    async def core_account(account_id: str) -> dict[str, str]:
        return {"account_id": account_id}

    @extension_router.get("/{record_id}")
    async def extension_account(record_id: str) -> dict[str, str]:
        return {"record_id": record_id}

    registry.register_api_router("customer.accounts", extension_router, mount=ExtensionApiRouterMount.API_V1)

    with pytest.raises(
        ExtensionContributionError,
        match=r"GET /api/v1/accounts/\{record_id\} collides with GET /api/v1/accounts/\{account_id\}",
    ):
        mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)

    assert [route.path for route in app.routes].count("/api/v1/accounts/{record_id}") == 0


def test_extension_api_router_rejects_collisions_between_extensions_in_sorted_id_order() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    alpha_router = APIRouter(dependencies=_AUTHENTICATED, prefix="/accounts")
    zeta_router = APIRouter(dependencies=_AUTHENTICATED, prefix="/accounts")

    @alpha_router.get("/{account_id}")
    async def alpha_account(account_id: str) -> dict[str, str]:
        return {"account_id": account_id}

    @zeta_router.get("/{record_id}")
    async def zeta_account(record_id: str) -> dict[str, str]:
        return {"record_id": record_id}

    registry.register_api_router("zeta", zeta_router, mount=ExtensionApiRouterMount.API_V1)
    registry.register_api_router("alpha", alpha_router, mount=ExtensionApiRouterMount.API_V1)

    with pytest.raises(
        ExtensionContributionError,
        match=r"router 'zeta'.*GET /api/v1/accounts/\{record_id\}.*GET /api/v1/accounts/\{account_id\}",
    ):
        mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)

    assert all(not route.path.startswith("/api/v1/accounts") for route in app.routes)


def test_extension_api_router_allows_distinct_methods_for_the_same_path_shape() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    extension_router = APIRouter(dependencies=_AUTHENTICATED, prefix="/accounts")

    @app.get("/api/v1/accounts/{account_id}")
    async def get_account(account_id: str) -> dict[str, str]:
        return {"account_id": account_id}

    @extension_router.post("/{record_id}")
    async def update_account(record_id: str) -> dict[str, str]:
        return {"record_id": record_id}

    registry.register_api_router("customer.accounts", extension_router, mount=ExtensionApiRouterMount.API_V1)

    mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)

    assert any(
        route.path == "/api/v1/accounts/{record_id}" and getattr(route, "methods", None) == {"POST"}
        for route in app.routes
    )


@pytest.mark.parametrize(
    ("mount", "path", "message"),
    (
        (ExtensionApiRouterMount.API_V1, "/api/v1/customer", "already includes /api/v1"),
        (ExtensionApiRouterMount.FIXED_PATH, "/api/v1/customer", "must use API_V1"),
    ),
)
def test_extension_api_router_rejects_ambiguous_api_v1_prefix(
    mount: ExtensionApiRouterMount,
    path: str,
    message: str,
) -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    router = APIRouter(dependencies=_AUTHENTICATED)
    router.add_api_route(path, lambda: {"ok": True}, methods=["GET"])
    registry.register_api_router("customer.ambiguous", router, mount=mount)

    with pytest.raises(ExtensionContributionError, match=message):
        mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)


def test_extension_api_router_rejects_non_http_and_empty_routers() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    websocket_router = APIRouter(dependencies=_AUTHENTICATED)

    @websocket_router.websocket("/socket")
    async def socket() -> None:
        return None

    registry.register_api_router("customer.websocket", websocket_router, mount=ExtensionApiRouterMount.FIXED_PATH)
    with pytest.raises(ExtensionContributionError, match="only FastAPI HTTP routes"):
        mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)

    empty_registry = ExtensionContributionRegistry()
    empty_registry.register_api_router(
        "customer.empty", APIRouter(dependencies=_AUTHENTICATED), mount=ExtensionApiRouterMount.API_V1
    )
    with pytest.raises(ExtensionContributionError, match="has no HTTP routes"):
        mount_extension_api_routers(_app(), registry=empty_registry, principal_dependencies=_PRINCIPALS)


@pytest.mark.asyncio
async def test_application_lifespan_mounts_routes_registered_during_application_initialization(monkeypatch) -> None:
    from app import lifespan as lifespan_module
    from app.extension_api import get_current_user

    app = _app()
    router = APIRouter(prefix="/customer", dependencies=[Depends(get_current_user)])
    events: list[str] = []

    @router.get("/ready")
    async def customer_ready() -> dict[str, bool]:
        return {"ready": True}

    class _Application:
        registry = object()

        async def shutdown(self) -> None:
            return None

    async def get_application() -> _Application:
        events.append("extension_registered")
        extension_contribution_registry.register_api_router(
            "customer.api",
            router,
            mount=ExtensionApiRouterMount.API_V1,
        )
        return _Application()

    async def no_async_cleanup(*_args, **_kwargs) -> None:
        return None

    snapshot = extension_contribution_registry.snapshot()
    monkeypatch.setattr(lifespan_module, "_start_observability", lambda: None)
    monkeypatch.setattr(lifespan_module, "_check_customer_toolkit_sandbox", lambda _app: None)
    monkeypatch.setattr(lifespan_module, "_prewarm_llm_providers", no_async_cleanup)
    monkeypatch.setattr("framework.budget.funder_runtime.start_funder_runtime", no_async_cleanup)
    monkeypatch.setattr("app.lifespan.start_funder_runtime", no_async_cleanup)
    monkeypatch.setattr("framework.budget.funder_runtime.close_funder_runtime", no_async_cleanup)
    monkeypatch.setattr("app.lifespan.close_funder_runtime", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: "web")
    monkeypatch.setattr(lifespan_module, "drain_background_tasks", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "_cleanup_knowledge_bases", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "_cleanup_services", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "_close_shared_http_client", no_async_cleanup)
    monkeypatch.setattr("framework.extensions.shutdown.run_extension_shutdown_hooks", no_async_cleanup)
    monkeypatch.setattr("app.lifespan.run_extension_shutdown_hooks", no_async_cleanup)
    monkeypatch.setattr("framework.bootstrap.startup.get_application", get_application)
    monkeypatch.setattr("app.lifespan.get_application", get_application)
    monkeypatch.setattr("framework.tools.tool_pool.init_tool_pools", lambda: None)
    monkeypatch.setattr("app.lifespan.init_tool_pools", lambda: None)
    monkeypatch.setattr("framework.tools.tool_pool.shutdown_tool_pools", no_async_cleanup)
    monkeypatch.setattr("app.lifespan.shutdown_tool_pools", no_async_cleanup)
    monkeypatch.setattr("framework.streaming.capacity.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.lifespan.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.endpoints.shared.set_agent_registry", lambda _registry: None)
    monkeypatch.setattr("app.lifespan.set_agent_registry", lambda _registry: None)

    try:
        async with lifespan_module.lifespan(app):
            events.append("serving")
            assert "/api/v1/customer/ready" in app.openapi()["paths"]
    finally:
        extension_contribution_registry.restore(snapshot)

    assert events == ["extension_registered", "serving"]


def _register(router: APIRouter, **kwargs) -> ExtensionContributionRegistry:
    registry = ExtensionContributionRegistry()
    registry.register_api_router("customer.api", router, mount=ExtensionApiRouterMount.API_V1, **kwargs)
    return registry


def test_extension_route_without_a_principal_dependency_is_rejected_at_mount() -> None:
    router = APIRouter(prefix="/customer")

    @router.get("/accounts/{account_id}")
    async def get_account(account_id: str) -> dict[str, str]:
        return {"account_id": account_id}

    with pytest.raises(ExtensionContributionError, match=r"GET /customer/accounts/\{account_id\} has no principal"):
        mount_extension_api_routers(_app(), registry=_register(router), principal_dependencies=_PRINCIPALS)


def test_route_level_and_nested_principal_dependencies_both_count() -> None:
    router = APIRouter(prefix="/customer")

    def _account(principal: str = Depends(_principal)) -> str:
        return principal

    @router.get("/direct")
    async def direct(principal: str = Depends(_principal)) -> dict[str, str]:
        return {"principal": principal}

    @router.get("/nested")
    async def nested(account: str = Depends(_account)) -> dict[str, str]:
        return {"account": account}

    app = _app()
    mount_extension_api_routers(app, registry=_register(router), principal_dependencies=_PRINCIPALS)
    assert {"/api/v1/customer/direct", "/api/v1/customer/nested"} <= set(app.openapi()["paths"])


def test_declared_public_routes_mount() -> None:
    router = APIRouter(prefix="/customer")

    @router.get("/.well-known/jwks.json")
    async def jwks() -> dict[str, list]:
        return {"keys": []}

    app = _app()
    registry = _register(router, public_routes={("GET", "/customer/.well-known/jwks.json"): "Public signing keys."})
    mount_extension_api_routers(app, registry=registry, principal_dependencies=_PRINCIPALS)

    with TestClient(app) as client:
        assert client.get("/api/v1/customer/.well-known/jwks.json").json() == {"keys": []}


@pytest.mark.parametrize(
    ("public_routes", "message"),
    [
        ({("GET", "/customer/gone"): "Removed long ago."}, "lists public routes it does not serve: GET /customer/gone"),
        ({("GET", "/customer/private"): "Not really public."}, "already verifies a principal"),
    ],
)
def test_stale_or_redundant_public_routes_are_rejected(public_routes, message) -> None:
    router = APIRouter(prefix="/customer", dependencies=_AUTHENTICATED)

    @router.get("/private")
    async def private() -> dict[str, bool]:
        return {"ok": True}

    with pytest.raises(ExtensionContributionError, match=message):
        mount_extension_api_routers(
            _app(), registry=_register(router, public_routes=public_routes), principal_dependencies=_PRINCIPALS
        )


@pytest.mark.parametrize(
    "public_routes",
    [{("get", "/customer/x"): "lowercase method"}, {("GET", "customer/x"): "no slash"}, {("GET", "/customer/x"): " "}],
)
def test_public_route_entries_are_validated_at_registration(public_routes) -> None:
    with pytest.raises(ExtensionContributionError):
        _register(APIRouter(), public_routes=public_routes)


def test_core_reserves_internal_paths() -> None:
    registry = ExtensionContributionRegistry()
    router = APIRouter(dependencies=_AUTHENTICATED)

    @router.post("/internal/customer/events")
    async def event() -> None:
        return None

    registry.register_api_router("customer.callback", router, mount=ExtensionApiRouterMount.FIXED_PATH)
    with pytest.raises(ExtensionContributionError, match="Core reserves"):
        mount_extension_api_routers(_app(), registry=registry, principal_dependencies=_PRINCIPALS)


def test_mounting_requires_the_host_principal_dependencies() -> None:
    with pytest.raises(ExtensionContributionError, match="principal dependencies"):
        mount_extension_api_routers(_app(), registry=ExtensionContributionRegistry(), principal_dependencies=())


def test_hello_extension_router_mounts_with_the_host_principal_check(monkeypatch) -> None:
    """The documented example passes the real mount-time check and refuses anonymous requests."""
    from pathlib import Path

    from app.extension_api import get_current_principal, get_current_user
    from app.middleware import auth0_middleware

    monkeypatch.setattr(auth0_middleware.settings, "DEV_AUTH_BYPASS", False)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3] / "examples" / "hello_extension"))
    from hello_extension import api

    registry = ExtensionContributionRegistry()
    registry.register_api_router("hello.api", api.router, mount=ExtensionApiRouterMount.API_V1)
    app = _app()
    mount_extension_api_routers(
        app, registry=registry, principal_dependencies=(get_current_principal, get_current_user)
    )

    with TestClient(app) as client:
        response = client.get("/api/v1/hello/greetings")
    assert response.status_code in {401, 403}

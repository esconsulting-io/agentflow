from __future__ import annotations

from fastapi import APIRouter, FastAPI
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
from framework.llm.model_registry import set_model_catalog_ready

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _AccountResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account_id: str


def _app() -> FastAPI:
    return FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


def test_extension_api_routers_mount_at_explicit_namespaces_and_refresh_openapi() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    v1_router = APIRouter(prefix="/customer", tags=["customer"])
    fixed_router = APIRouter(tags=["customer-callback"])

    @v1_router.get("/accounts/{account_id}", response_model=_AccountResponse)
    async def get_account(account_id: str) -> _AccountResponse:
        return _AccountResponse(account_id=account_id)

    @fixed_router.post("/internal/customer/events", status_code=204)
    async def receive_event() -> None:
        return None

    registry.register_api_router("customer.v1", v1_router, mount=ExtensionApiRouterMount.API_V1)
    registry.register_api_router("customer.callback", fixed_router, mount=ExtensionApiRouterMount.FIXED_PATH)

    assert "/api/v1/customer/accounts/{account_id}" not in app.openapi()["paths"]

    mount_extension_api_routers(app, registry=registry)
    schema = app.openapi()

    assert schema["paths"]["/api/v1/customer/accounts/{account_id}"]["get"]["tags"] == ["customer"]
    assert schema["paths"]["/internal/customer/events"]["post"]["responses"]["204"]["description"]
    assert "/api/v1/internal/customer/events" not in schema["paths"]
    assert "_AccountResponse" in schema["components"]["schemas"]

    with TestClient(app) as client:
        response = client.get("/api/v1/customer/accounts/acct-123")
    assert response.status_code == 200
    assert response.json() == {"account_id": "acct-123"}


def test_extension_api_router_mounting_is_deterministic_and_idempotent() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    alpha_router = APIRouter()
    zeta_router = APIRouter()

    @alpha_router.get("/alpha")
    async def alpha() -> dict[str, str]:
        return {"route": "alpha"}

    @zeta_router.get("/zeta")
    async def zeta() -> dict[str, str]:
        return {"route": "zeta"}

    registry.register_api_router("zeta", zeta_router, mount=ExtensionApiRouterMount.API_V1)
    registry.register_api_router("alpha", alpha_router, mount=ExtensionApiRouterMount.API_V1)

    mount_extension_api_routers(app, registry=registry)
    mount_extension_api_routers(app, registry=registry)

    extension_paths = [route.path for route in app.routes if route.path.startswith("/api/v1/")]
    assert extension_paths == ["/api/v1/alpha", "/api/v1/zeta"]


def test_extension_api_router_rejects_parameter_shape_collision_before_mounting() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    extension_router = APIRouter(prefix="/accounts")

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
        mount_extension_api_routers(app, registry=registry)

    assert [route.path for route in app.routes].count("/api/v1/accounts/{record_id}") == 0


def test_extension_api_router_rejects_collisions_between_extensions_in_sorted_id_order() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    alpha_router = APIRouter(prefix="/accounts")
    zeta_router = APIRouter(prefix="/accounts")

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
        mount_extension_api_routers(app, registry=registry)

    assert all(not route.path.startswith("/api/v1/accounts") for route in app.routes)


def test_extension_api_router_allows_distinct_methods_for_the_same_path_shape() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    extension_router = APIRouter(prefix="/accounts")

    @app.get("/api/v1/accounts/{account_id}")
    async def get_account(account_id: str) -> dict[str, str]:
        return {"account_id": account_id}

    @extension_router.post("/{record_id}")
    async def update_account(record_id: str) -> dict[str, str]:
        return {"record_id": record_id}

    registry.register_api_router("customer.accounts", extension_router, mount=ExtensionApiRouterMount.API_V1)

    mount_extension_api_routers(app, registry=registry)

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
    router = APIRouter()
    router.add_api_route(path, lambda: {"ok": True}, methods=["GET"])
    registry.register_api_router("customer.ambiguous", router, mount=mount)

    with pytest.raises(ExtensionContributionError, match=message):
        mount_extension_api_routers(app, registry=registry)


def test_extension_api_router_rejects_non_http_and_empty_routers() -> None:
    app = _app()
    registry = ExtensionContributionRegistry()
    websocket_router = APIRouter()

    @websocket_router.websocket("/socket")
    async def socket() -> None:
        return None

    registry.register_api_router("customer.websocket", websocket_router, mount=ExtensionApiRouterMount.FIXED_PATH)
    with pytest.raises(ExtensionContributionError, match="only FastAPI HTTP routes"):
        mount_extension_api_routers(app, registry=registry)

    empty_registry = ExtensionContributionRegistry()
    empty_registry.register_api_router("customer.empty", APIRouter(), mount=ExtensionApiRouterMount.API_V1)
    with pytest.raises(ExtensionContributionError, match="has no HTTP routes"):
        mount_extension_api_routers(_app(), registry=empty_registry)


@pytest.mark.asyncio
async def test_application_lifespan_mounts_routes_registered_during_application_initialization(monkeypatch) -> None:
    from app import lifespan as lifespan_module

    app = _app()
    router = APIRouter(prefix="/customer")
    events: list[str] = []

    @router.get("/ready")
    async def customer_ready() -> dict[str, bool]:
        return {"ready": True}

    class _Application:
        registry = object()
        main_agent = object()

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
    monkeypatch.setattr(lifespan_module, "_enable_llmobs", lambda: None)
    monkeypatch.setattr(lifespan_module, "_check_customer_toolkit_sandbox", lambda _app: None)
    monkeypatch.setattr(lifespan_module, "_prewarm_llm_providers", no_async_cleanup)
    monkeypatch.setattr("framework.budget.funder_runtime.start_funder_runtime", no_async_cleanup)
    monkeypatch.setattr("framework.budget.funder_runtime.close_funder_runtime", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: "web")
    monkeypatch.setattr(lifespan_module, "drain_background_tasks", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "_cleanup_knowledge_bases", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "_cleanup_services", no_async_cleanup)
    monkeypatch.setattr(lifespan_module, "_close_shared_http_client", no_async_cleanup)
    monkeypatch.setattr("framework.extensions.shutdown.run_extension_shutdown_hooks", no_async_cleanup)
    monkeypatch.setattr("config.settings.MODEL_CATALOG_AUTO_REFRESH", False)
    monkeypatch.setattr("framework.bootstrap.startup.get_application", get_application)
    monkeypatch.setattr("framework.tools.tool_pool.init_tool_pools", lambda: None)
    monkeypatch.setattr("framework.tools.tool_pool.shutdown_tool_pools", no_async_cleanup)
    monkeypatch.setattr("framework.utils.sse.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.endpoints.shared.set_agent_registry", lambda _registry: None)

    try:
        async with lifespan_module.lifespan(app):
            events.append("serving")
            assert "/api/v1/customer/ready" in app.openapi()["paths"]
    finally:
        extension_contribution_registry.restore(snapshot)
        # The real lifespan gates the model catalog (set_model_catalog_ready(False))
        # and nothing in a unit-test process ever re-applies a snapshot; restore the
        # import-time default so later tests see a ready catalog.
        set_model_catalog_ready(True)

    assert events == ["extension_registered", "serving"]

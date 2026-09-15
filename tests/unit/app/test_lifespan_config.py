import asyncio
from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
import pytest

from app import lifespan as lifespan_module
from framework.llm.model_registry import is_model_catalog_ready, set_model_catalog_ready


@pytest.mark.parametrize("environment", ["dev", "development", "test", "testing", "local"])
def test_worker_mode_defaults_to_both_only_in_local_development(monkeypatch, environment):
    monkeypatch.delenv("WORKER_MODE", raising=False)
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", environment)

    assert lifespan_module.resolve_worker_mode() == "both"


@pytest.mark.parametrize("environment", ["dev-next", "stage", "staging", "prod", "production", "qa"])
def test_worker_mode_is_required_outside_local_development(monkeypatch, environment):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", environment)
    monkeypatch.delenv("WORKER_MODE", raising=False)

    with pytest.raises(RuntimeError, match="WORKER_MODE must be explicitly set"):
        lifespan_module.resolve_worker_mode()


@pytest.mark.parametrize("configured_value", ["", "   "])
def test_blank_worker_mode_is_not_an_explicit_production_role(monkeypatch, configured_value):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    monkeypatch.setenv("WORKER_MODE", configured_value)

    with pytest.raises(RuntimeError, match="WORKER_MODE must be explicitly set"):
        lifespan_module.resolve_worker_mode()


def test_worker_mode_accepts_known_modes(monkeypatch):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    for mode in ("web", "worker", "both"):
        monkeypatch.setenv("WORKER_MODE", mode)
        assert lifespan_module.resolve_worker_mode() == mode


def test_worker_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "sidecar")

    with pytest.raises(RuntimeError, match="WORKER_MODE"):
        lifespan_module.resolve_worker_mode()


@pytest.mark.parametrize("environment", ["dev", "development", "test", "testing", "local"])
def test_control_database_is_optional_only_in_local_development(monkeypatch, environment):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(lifespan_module.settings, "LOCAL_DEVELOPMENT", False)
    monkeypatch.setattr(lifespan_module.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")

    lifespan_module._validate_control_database_configured()


@pytest.mark.parametrize(
    ("environment", "local_development"),
    [("dev-next", True), ("qa", True), ("stage", True), ("production", True), ("production", False)],
)
def test_control_database_is_required_for_every_deployed_agentflow(monkeypatch, environment, local_development):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(lifespan_module.settings, "LOCAL_DEVELOPMENT", local_development)
    monkeypatch.setattr(lifespan_module.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "")

    with pytest.raises(RuntimeError, match="AGENTFLOW_CONTROL_DATABASE_URL is required"):
        lifespan_module._validate_control_database_configured()


def test_control_database_allows_deployed_agentflow(monkeypatch):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    monkeypatch.setattr(lifespan_module.settings, "LOCAL_DEVELOPMENT", False)
    monkeypatch.setattr(
        lifespan_module.config_settings,
        "AGENTFLOW_CONTROL_DATABASE_URL",
        "postgresql+asyncpg://control/agentflow_control",
    )

    lifespan_module._validate_control_database_configured()


def test_llmobs_disabled_is_noop(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "false")
    enable = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)

    lifespan_module._enable_llmobs()

    enable.assert_not_called()


def test_llmobs_enable_succeeds(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    monkeypatch.setenv("DD_LLMOBS_ML_APP", "test-agentflow")
    enable = MagicMock()
    info = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)
    monkeypatch.setattr(lifespan_module.logger, "info", info)

    lifespan_module._enable_llmobs()

    enable.assert_called_once_with(ml_app="test-agentflow")
    info.assert_called_once_with("Datadog LLM Observability enabled (ml_app=test-agentflow)")


@pytest.mark.parametrize(
    "error",
    [
        ImportError("ddtrace unavailable"),
        OSError("Datadog transport unavailable"),
        RuntimeError("Datadog initialization failed"),
        ValueError("DD_API_KEY is required for agentless mode"),
    ],
)
def test_llmobs_known_setup_failures_warn_without_escaping(monkeypatch, error):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    enable = MagicMock(side_effect=error)
    warning = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    lifespan_module._enable_llmobs()

    warning.assert_called_once_with(
        "Failed to enable Datadog LLM Observability",
        event="llmobs.enable_failed",
        data={"error_type": type(error).__name__},
        exc_info=True,
    )


def test_llmobs_unexpected_errors_surface(monkeypatch):
    monkeypatch.setenv("DD_LLMOBS_ENABLED", "true")
    enable = MagicMock(side_effect=TypeError("unexpected API misuse"))
    warning = MagicMock()
    monkeypatch.setattr("ddtrace.llmobs.LLMObs.enable", enable)
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    with pytest.raises(TypeError, match="unexpected API misuse"):
        lifespan_module._enable_llmobs()

    warning.assert_not_called()


def _configure_lifespan_test(monkeypatch, *, worker_mode: str) -> tuple[FastAPI, AsyncMock, list[AsyncMock]]:
    class Application:
        registry = object()
        main_agent = object()

        async def shutdown(self) -> None:
            return None

    async def get_application() -> Application:
        return Application()

    async def no_async_work(*_args, **_kwargs) -> None:
        return None

    initialize_worker_tenants = AsyncMock()
    worker_loops = [AsyncMock() for _ in range(8)]
    monkeypatch.setattr(lifespan_module, "_enable_llmobs", lambda: None)
    monkeypatch.setattr(lifespan_module, "_check_customer_toolkit_sandbox", lambda _app: None)
    monkeypatch.setattr(lifespan_module, "_prewarm_llm_providers", no_async_work)
    # Infrastructure connections are tested by test_funder_runtime_lifecycle;
    # this fixture tests process-role scheduling and catalog initialization.
    monkeypatch.setattr("framework.budget.funder_runtime.start_funder_runtime", no_async_work)
    monkeypatch.setattr("framework.budget.funder_runtime.close_funder_runtime", no_async_work)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: worker_mode)
    monkeypatch.setattr(lifespan_module, "_initialize_worker_tenant_names", initialize_worker_tenants)
    for name, worker_loop in zip(
        (
            "_run_worker_tenant_discovery",
            "_run_batch_worker",
            "_run_stale_calls_cleanup",
            "_run_approval_cleanup",
            "_run_expired_cache_cleanup",
            "_run_scheduled_job_worker",
            "_run_outbox_worker",
            "_run_mcp_token_refresh_worker",
        ),
        worker_loops,
        strict=True,
    ):
        monkeypatch.setattr(lifespan_module, name, worker_loop)
    monkeypatch.setattr(lifespan_module, "drain_background_tasks", no_async_work)
    monkeypatch.setattr(lifespan_module, "_cleanup_knowledge_bases", no_async_work)
    monkeypatch.setattr(lifespan_module, "_cleanup_services", no_async_work)
    monkeypatch.setattr(lifespan_module, "_close_shared_http_client", no_async_work)
    monkeypatch.setattr("framework.extensions.shutdown.run_extension_shutdown_hooks", no_async_work)
    monkeypatch.setattr("config.settings.MODEL_CATALOG_AUTO_REFRESH", False)
    monkeypatch.setattr("config.settings.MCP_TOKEN_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr("framework.bootstrap.startup.get_application", get_application)
    monkeypatch.setattr("framework.extensions.load_configured_extensions", lambda: None)
    monkeypatch.setattr("framework.extensions.api_routes.mount_extension_api_routers", lambda _app: None)
    monkeypatch.setattr("framework.tools.tool_pool.init_tool_pools", lambda: None)
    monkeypatch.setattr("framework.tools.tool_pool.shutdown_tool_pools", no_async_work)
    monkeypatch.setattr("framework.utils.sse.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.endpoints.shared.set_agent_registry", lambda _registry: None)
    return FastAPI(), initialize_worker_tenants, worker_loops


@pytest.mark.asyncio
async def test_worker_lifespan_initializes_tenant_discovery_before_serving(monkeypatch):
    app, initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="worker")
    try:
        async with lifespan_module.lifespan(app):
            assert app.state.worker_mode == "worker"
            initialize_worker_tenants.assert_awaited_once_with()
    finally:
        set_model_catalog_ready(True)


@pytest.mark.asyncio
async def test_web_lifespan_skips_background_workers(monkeypatch):
    app, initialize_worker_tenants, worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")

    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "web"
        initialize_worker_tenants.assert_not_awaited()
        assert app.state.worker_tasks == []
        for worker_loop in worker_loops:
            worker_loop.assert_not_called()


@pytest.mark.asyncio
async def test_web_lifespan_keeps_restored_catalog_ready_when_auto_refresh_is_disabled(monkeypatch):
    app, _initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")
    service = MagicMock(active_snapshot_id="catalog:restored")
    monkeypatch.setattr(lifespan_module, "_initialize_model_catalog_readiness", AsyncMock())
    monkeypatch.setattr("framework.llm.model_catalog.get_model_catalog_service", lambda: service)
    monkeypatch.setattr("framework.llm.model_catalog_store.database_catalog_persistence_configured", lambda: False)
    set_model_catalog_ready(False)

    async with lifespan_module.lifespan(app):
        assert is_model_catalog_ready() is True

    set_model_catalog_ready(True)


@pytest.mark.asyncio
async def test_lifespan_loads_shared_catalog_starts_replica_sync_and_closes_store(monkeypatch):
    from framework.llm import model_catalog, model_catalog_store

    app, _initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")
    service = MagicMock()
    service.active_snapshot_id = "catalog:startup-test"
    service.load_persisted_snapshot_from_database = AsyncMock(return_value=True)
    refresh_loop = AsyncMock()
    replica_sync_loop = AsyncMock()
    close_store = AsyncMock()
    monkeypatch.setattr("config.settings.MODEL_CATALOG_AUTO_REFRESH", True)
    monkeypatch.setattr(model_catalog, "get_model_catalog_service", lambda: service)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr(model_catalog_store, "close_model_catalog_store", close_store)
    monkeypatch.setattr(lifespan_module, "_run_model_catalog_refresh", refresh_loop)
    monkeypatch.setattr(lifespan_module, "_run_model_catalog_replica_sync", replica_sync_loop)

    async with lifespan_module.lifespan(app):
        service.load_persisted_snapshot_from_database.assert_awaited_once_with()
        service.load_persisted_snapshot.assert_called_once_with()
        await asyncio.gather(*app.state.worker_tasks)
        refresh_loop.assert_awaited_once_with()
        replica_sync_loop.assert_awaited_once_with()

    close_store.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_lifespan_loads_extensions_before_catalog_restoration(monkeypatch):
    startup_order: list[str] = []

    app, _initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")

    def load_extensions() -> None:
        startup_order.append("extensions")

    async def restore_catalog() -> None:
        startup_order.append("catalog")

    monkeypatch.setattr("framework.extensions.load_configured_extensions", load_extensions)
    monkeypatch.setattr(lifespan_module, "_initialize_model_catalog_readiness", restore_catalog)

    async with lifespan_module.lifespan(app):
        assert startup_order[:2] == ["extensions", "catalog"]


@pytest.mark.asyncio
async def test_replica_sync_runs_when_auto_refresh_is_disabled(monkeypatch):
    from framework.llm import model_catalog_store

    app, _initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")
    refresh_loop = AsyncMock()
    replica_sync_loop = AsyncMock()
    monkeypatch.setattr(lifespan_module, "_initialize_model_catalog_readiness", AsyncMock())
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr(lifespan_module, "_run_model_catalog_refresh", refresh_loop)
    monkeypatch.setattr(lifespan_module, "_run_model_catalog_replica_sync", replica_sync_loop)

    async with lifespan_module.lifespan(app):
        await asyncio.gather(*app.state.worker_tasks)
        refresh_loop.assert_not_awaited()
        replica_sync_loop.assert_awaited_once_with()


@pytest.mark.asyncio
async def test_catalog_startup_uses_static_catalog_when_configured_store_is_unavailable(monkeypatch):
    from framework.llm import model_catalog, model_catalog_store

    class EmptyCatalogService:
        active_snapshot_id = None

        async def load_persisted_snapshot_from_database(self) -> bool:
            raise RuntimeError("unmigrated store")

        def load_persisted_snapshot(self) -> bool:
            return False

    monkeypatch.setattr(model_catalog, "get_model_catalog_service", EmptyCatalogService)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr("framework.control_database.health_check_control_database", AsyncMock(return_value=False))
    warning = MagicMock()
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    try:
        await lifespan_module._initialize_model_catalog_readiness()
    finally:
        set_model_catalog_ready(True)

    assert warning.call_args.kwargs["event"] == "model_catalog.startup_static_fallback"


@pytest.mark.asyncio
async def test_catalog_startup_continues_degraded_with_validated_local_snapshot(monkeypatch):
    from framework.llm import model_catalog, model_catalog_store

    class LocalCatalogService:
        active_snapshot_id: str | None = None

        async def load_persisted_snapshot_from_database(self) -> bool:
            raise RuntimeError("unreadable store")

        def load_persisted_snapshot(self) -> bool:
            self.active_snapshot_id = "catalog:validated-local"
            return True

    service = LocalCatalogService()
    warning = MagicMock()
    monkeypatch.setattr(model_catalog, "get_model_catalog_service", lambda: service)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    try:
        await lifespan_module._initialize_model_catalog_readiness()
    finally:
        set_model_catalog_ready(True)

    assert service.active_snapshot_id == "catalog:validated-local"
    assert warning.call_args.kwargs["event"] == "model_catalog.startup_degraded"


@pytest.mark.asyncio
async def test_fresh_control_database_bootstraps_catalog_before_startup_completes(monkeypatch):
    from framework.llm import model_catalog, model_catalog_store

    class FreshCatalogService:
        active_snapshot_id: str | None = None

        async def load_persisted_snapshot_from_database(self) -> bool:
            return False

        def load_persisted_snapshot(self) -> bool:
            return False

        async def refresh(self) -> None:
            self.active_snapshot_id = "catalog:first-install"

    service = FreshCatalogService()
    monkeypatch.setattr(model_catalog, "get_model_catalog_service", lambda: service)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr("framework.control_database.health_check_control_database", AsyncMock(return_value=True))

    try:
        await lifespan_module._initialize_model_catalog_readiness()
    finally:
        set_model_catalog_ready(True)

    assert service.active_snapshot_id == "catalog:first-install"


@pytest.mark.asyncio
async def test_fresh_control_database_bootstraps_when_empty_head_is_reported_as_load_error(monkeypatch):
    from framework.llm import model_catalog, model_catalog_store

    class FreshCatalogService:
        active_snapshot_id: str | None = None

        async def load_persisted_snapshot_from_database(self) -> bool:
            raise RuntimeError("Configured global model catalog database has no committed head")

        def load_persisted_snapshot(self) -> bool:
            return False

        async def refresh(self) -> None:
            self.active_snapshot_id = "catalog:first-install"

    service = FreshCatalogService()
    monkeypatch.setattr(model_catalog, "get_model_catalog_service", lambda: service)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    monkeypatch.setattr("framework.control_database.health_check_control_database", AsyncMock(return_value=True))

    try:
        await lifespan_module._initialize_model_catalog_readiness()
    finally:
        set_model_catalog_ready(True)

    assert service.active_snapshot_id == "catalog:first-install"


@pytest.mark.asyncio
async def test_fresh_control_database_uses_static_catalog_when_initial_refresh_fails(monkeypatch):
    from framework.llm import model_catalog, model_catalog_store

    class FreshCatalogService:
        active_snapshot_id = None

        async def load_persisted_snapshot_from_database(self) -> bool:
            return False

        def load_persisted_snapshot(self) -> bool:
            return False

        async def refresh(self) -> None:
            raise RuntimeError("provider catalog unavailable")

    monkeypatch.setattr(model_catalog, "get_model_catalog_service", FreshCatalogService)
    monkeypatch.setattr(model_catalog_store, "database_catalog_persistence_configured", lambda: True)
    warning = MagicMock()
    monkeypatch.setattr(lifespan_module.logger, "warning", warning)

    try:
        await lifespan_module._initialize_model_catalog_readiness()
    finally:
        set_model_catalog_ready(True)

    assert warning.call_args.kwargs["event"] == "model_catalog.startup_static_fallback"

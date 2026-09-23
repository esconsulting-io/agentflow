from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
import pytest

from app import lifespan as lifespan_module
from framework.llm.model_registry import set_model_catalog_ready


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

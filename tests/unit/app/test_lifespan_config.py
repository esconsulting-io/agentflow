from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
import pytest

from app import lifespan as lifespan_module
from framework.slack import http_dispatcher
from tests.fixtures.process_settings import configure_process_settings, reset_process_settings


@pytest.mark.parametrize("environment", ["dev", "development", "test", "testing", "local"])
def test_worker_mode_defaults_to_both_only_in_local_development(monkeypatch, environment):
    reset_process_settings(monkeypatch, "WORKER_MODE")
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", environment)

    assert lifespan_module.resolve_worker_mode() == "both"


@pytest.mark.parametrize("environment", ["dev-next", "stage", "staging", "prod", "production", "qa"])
def test_worker_mode_is_required_outside_local_development(monkeypatch, environment):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", environment)
    reset_process_settings(monkeypatch, "WORKER_MODE")

    with pytest.raises(RuntimeError, match="WORKER_MODE must be explicitly set"):
        lifespan_module.resolve_worker_mode()


@pytest.mark.parametrize("configured_value", ["", "   "])
def test_blank_worker_mode_is_not_an_explicit_production_role(monkeypatch, configured_value):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")

    configure_process_settings(monkeypatch, WORKER_MODE=configured_value)
    with pytest.raises(RuntimeError, match="WORKER_MODE must be explicitly set"):
        lifespan_module.resolve_worker_mode()


def test_worker_mode_accepts_known_modes(monkeypatch):
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    for mode in ("web", "worker", "both"):
        configure_process_settings(monkeypatch, WORKER_MODE=mode)
        assert lifespan_module.resolve_worker_mode() == mode


def test_worker_mode_rejects_unknown_value(monkeypatch):

    with pytest.raises(ValueError, match="WORKER_MODE"):
        configure_process_settings(monkeypatch, WORKER_MODE="sidecar")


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

        async def shutdown(self) -> None:
            return None

    async def get_application() -> Application:
        return Application()

    async def no_async_work(*_args, **_kwargs) -> None:
        return None

    initialize_worker_tenants = AsyncMock()
    worker_loops = [AsyncMock() for _ in range(7)]
    monkeypatch.setattr(lifespan_module, "_enable_llmobs", lambda: None)
    monkeypatch.setattr(lifespan_module, "_check_customer_toolkit_sandbox", lambda _app, **_kwargs: None)
    monkeypatch.setattr(lifespan_module, "_prewarm_llm_providers", no_async_work)
    # Infrastructure connections are tested by test_funder_runtime_lifecycle;
    # this fixture tests process-role scheduling and catalog initialization.
    monkeypatch.setattr("framework.budget.funder_runtime.start_funder_runtime", no_async_work)
    monkeypatch.setattr("app.lifespan.start_funder_runtime", no_async_work)
    monkeypatch.setattr("framework.budget.funder_runtime.close_funder_runtime", no_async_work)
    monkeypatch.setattr("app.lifespan.close_funder_runtime", no_async_work)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: worker_mode)
    monkeypatch.setattr(lifespan_module, "_initialize_worker_tenant_names", initialize_worker_tenants)
    for name, worker_loop in zip(
        (
            "_run_worker_tenant_discovery",
            "_run_batch_worker",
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
    monkeypatch.setattr("app.lifespan.run_extension_shutdown_hooks", no_async_work)
    monkeypatch.setattr("config.settings.MCP_TOKEN_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr("app.lifespan.MCP_TOKEN_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr("framework.bootstrap.startup.get_application", get_application)
    monkeypatch.setattr("app.lifespan.get_application", get_application)
    monkeypatch.setattr("framework.extensions.loader.load_configured_extensions", lambda: None)
    monkeypatch.setattr("app.lifespan.load_configured_extensions", lambda: None)
    monkeypatch.setattr("framework.extensions.api_routes.mount_extension_api_routers", lambda _app, **_kwargs: None)
    monkeypatch.setattr("app.lifespan.mount_extension_api_routers", lambda _app, **_kwargs: None)
    monkeypatch.setattr("framework.tools.tool_pool.init_tool_pools", lambda: None)
    monkeypatch.setattr("app.lifespan.init_tool_pools", lambda: None)
    monkeypatch.setattr("framework.tools.tool_pool.shutdown_tool_pools", no_async_work)
    monkeypatch.setattr("app.lifespan.shutdown_tool_pools", no_async_work)
    monkeypatch.setattr("framework.streaming.capacity.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.lifespan.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.endpoints.shared.set_agent_registry", lambda _registry: None)
    monkeypatch.setattr("app.lifespan.set_agent_registry", lambda _registry: None)
    return FastAPI(), initialize_worker_tenants, worker_loops


async def test_worker_lifespan_initializes_tenant_discovery_before_serving(monkeypatch):
    app, initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="worker")
    monkeypatch.setattr(http_dispatcher, "_turn_handler_factory", None)

    async def initialize_tenants():
        from app.slack_turn_handler import SlackAgentTurnHandler

        factory = http_dispatcher._turn_handler_factory
        assert factory is not None
        handler = factory(tenant_id="tenant-a", slack_client_factory=MagicMock(), integration_service=MagicMock())
        assert isinstance(handler, SlackAgentTurnHandler)

    initialize_worker_tenants.side_effect = initialize_tenants
    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "worker"
        initialize_worker_tenants.assert_awaited_once_with()


@pytest.mark.parametrize("control_url", ["", "postgresql://unreachable.invalid/retired"])
async def test_web_lifespan_skips_background_workers(monkeypatch, control_url):
    monkeypatch.delenv("AGENTFLOW_INSTALLATION_ID", raising=False)
    monkeypatch.setattr("config.settings.AGENTFLOW_CONTROL_DATABASE_URL", control_url)
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    app, initialize_worker_tenants, worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")

    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "web"
        initialize_worker_tenants.assert_not_awaited()
        assert app.state.worker_tasks == []
        for worker_loop in worker_loops:
            worker_loop.assert_not_called()


async def test_every_background_loop_is_supervised(monkeypatch):
    """ASYNC-3 / C27: each worker loop the lifespan starts is owned by ``supervise``, so a crash restarts it."""
    import asyncio

    from framework.workers.supervision import is_supervised

    app, _initialize_worker_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="worker")

    async def forever(*_args, **_kwargs) -> None:
        await asyncio.Future()

    for name in (
        "_run_worker_tenant_discovery",
        "_run_batch_worker",
        "_run_approval_cleanup",
        "_run_expired_cache_cleanup",
        "_run_scheduled_job_worker",
        "_run_outbox_worker",
        "_run_conversation_run_reaper",
        "_run_mcp_token_refresh_worker",
        "_run_mcp_projection_refresh_worker",
        "run_tenant_provisioning_worker",
        "run_funder_recovery_worker",
        "run_financial_projection_worker",
    ):
        monkeypatch.setattr(lifespan_module, name, forever)
    monkeypatch.setattr(lifespan_module, "REDIS_URL", "redis://unused")
    monkeypatch.setattr(lifespan_module, "MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr(lifespan_module.settings, "AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED", True)

    before = asyncio.all_tasks()
    async with lifespan_module.lifespan(app):
        await asyncio.sleep(0)
        started = asyncio.all_tasks() - before - {asyncio.current_task(), app.state.prewarm_task}
        assert len(app.state.worker_tasks) == 12
        assert all(is_supervised(task) for task in app.state.worker_tasks)
        assert {task for task in started if not task.done()} <= set(app.state.worker_tasks)

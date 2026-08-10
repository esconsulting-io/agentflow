from unittest.mock import AsyncMock, MagicMock

from fastapi import FastAPI
import pytest

from app import lifespan as lifespan_module


def test_worker_mode_defaults_to_both(monkeypatch):
    """Default is ``both`` so existing single-replica deployments don't
    silently lose batch processing / outbox draining / scheduled jobs on
    upgrade. Multi-replica deployments must explicitly set
    ``WORKER_MODE=web`` on extra API replicas."""
    monkeypatch.delenv("WORKER_MODE", raising=False)

    assert lifespan_module.resolve_worker_mode() == "both"


def test_worker_mode_accepts_known_modes(monkeypatch):
    for mode in ("web", "worker", "both"):
        monkeypatch.setenv("WORKER_MODE", mode)
        assert lifespan_module.resolve_worker_mode() == mode


def test_worker_mode_rejects_unknown_value(monkeypatch):
    monkeypatch.setenv("WORKER_MODE", "sidecar")

    with pytest.raises(RuntimeError, match="WORKER_MODE"):
        lifespan_module.resolve_worker_mode()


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


@pytest.mark.asyncio
async def test_worker_lifespan_initializes_tenant_discovery_before_serving(monkeypatch):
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
    monkeypatch.setattr(lifespan_module, "_enable_llmobs", lambda: None)
    monkeypatch.setattr(lifespan_module, "_check_customer_toolkit_sandbox", lambda _app: None)
    monkeypatch.setattr(lifespan_module, "_prewarm_llm_providers", no_async_work)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: "worker")
    monkeypatch.setattr(lifespan_module, "_initialize_worker_tenant_names", initialize_worker_tenants)
    monkeypatch.setattr(lifespan_module, "_run_worker_tenant_discovery", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_batch_worker", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_stale_calls_cleanup", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_approval_cleanup", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_expired_cache_cleanup", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_scheduled_job_worker", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_outbox_worker", no_async_work)
    monkeypatch.setattr(lifespan_module, "_run_mcp_token_refresh_worker", no_async_work)
    monkeypatch.setattr(lifespan_module, "drain_background_tasks", no_async_work)
    monkeypatch.setattr(lifespan_module, "_cleanup_knowledge_bases", no_async_work)
    monkeypatch.setattr(lifespan_module, "_cleanup_services", no_async_work)
    monkeypatch.setattr(lifespan_module, "_close_shared_http_client", no_async_work)
    monkeypatch.setattr("framework.extensions.shutdown.run_extension_shutdown_hooks", no_async_work)
    monkeypatch.setattr("config.settings.MODEL_CATALOG_AUTO_REFRESH", False)
    monkeypatch.setattr("config.settings.MCP_TOKEN_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr("framework.bootstrap.startup.get_application", get_application)
    monkeypatch.setattr("framework.extensions.api_routes.mount_extension_api_routers", lambda _app: None)
    monkeypatch.setattr("framework.tools.tool_pool.init_tool_pools", lambda: None)
    monkeypatch.setattr("framework.tools.tool_pool.shutdown_tool_pools", no_async_work)
    monkeypatch.setattr("framework.utils.sse.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("app.endpoints.shared.set_agent_registry", lambda _registry: None)

    async with lifespan_module.lifespan(FastAPI()):
        initialize_worker_tenants.assert_awaited_once_with()

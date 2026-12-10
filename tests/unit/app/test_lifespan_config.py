from types import SimpleNamespace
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


def _configure_lifespan_test(monkeypatch, *, worker_mode: str) -> tuple[FastAPI, MagicMock, list[AsyncMock]]:
    import asyncio

    class Application:
        registry = object()

        async def shutdown(self) -> None:
            return None

    async def get_application() -> Application:
        return Application()

    async def no_async_work(*_args, **_kwargs) -> None:
        return None

    # Worker tenant discovery is driven through its public collaborators: the lifespan resolves business tenants
    # (off the event loop) only when it runs background workers. test_lifespan_workers covers discovery itself.
    resolve_business_tenants = MagicMock(return_value=[])

    async def worker_loop(*_args, **_kwargs) -> None:
        await asyncio.Future()

    worker_loops = [AsyncMock(side_effect=worker_loop) for _ in range(7)]
    monkeypatch.setattr(lifespan_module, "start_observability", lambda: SimpleNamespace(name="none", notes=()))
    monkeypatch.setattr(lifespan_module, "customer_toolkits_enabled", lambda: False)
    monkeypatch.setattr(lifespan_module, "get_shared_http_client", lambda: None)
    monkeypatch.setattr(lifespan_module, "prewarm_provider_connections", no_async_work)
    # Infrastructure connections are tested by test_funder_runtime_lifecycle;
    # this fixture tests process-role scheduling and catalog initialization.
    monkeypatch.setattr("framework.budget.funder_runtime.start_funder_runtime", no_async_work)
    monkeypatch.setattr("app.lifespan.start_funder_runtime", no_async_work)
    monkeypatch.setattr("framework.budget.funder_runtime.close_funder_runtime", no_async_work)
    monkeypatch.setattr("app.lifespan.close_funder_runtime", no_async_work)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: worker_mode)
    monkeypatch.setattr(lifespan_module, "database_configured", lambda: True)
    monkeypatch.setattr(lifespan_module, "resolve_business_tenants", resolve_business_tenants)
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
    for name in (
        "_run_conversation_run_reaper",
        "_run_mcp_projection_refresh_worker",
        "run_tenant_provisioning_worker",
        "run_funder_recovery_worker",
        "run_financial_projection_worker",
    ):
        monkeypatch.setattr(lifespan_module, name, AsyncMock(side_effect=worker_loops[0].side_effect))
    monkeypatch.setattr(lifespan_module, "drain_background_tasks", no_async_work)
    monkeypatch.setattr(lifespan_module, "kb_registry", MagicMock())
    monkeypatch.setattr(lifespan_module, "ServiceRegistry", MagicMock(all=MagicMock(return_value={})))
    monkeypatch.setattr(lifespan_module, "close_mcp_sessions", no_async_work)
    monkeypatch.setattr(lifespan_module, "close_provider_metadata_client", no_async_work)
    monkeypatch.setattr(lifespan_module, "close_shared_http_client", no_async_work)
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
    return FastAPI(), resolve_business_tenants, worker_loops


async def test_worker_lifespan_initializes_tenant_discovery_before_serving(monkeypatch):
    app, resolve_business_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="worker")
    monkeypatch.setattr(http_dispatcher.slack_turn_handler_factory_slot, "value", None)

    def resolve_tenants() -> list[str]:
        from framework.slack.turn_handler import SlackAgentTurnHandler

        factory = http_dispatcher.slack_turn_handler_factory_slot.value
        assert factory is not None
        handler = factory(tenant_id="tenant-a", slack_client_factory=MagicMock(), integration_service=MagicMock())
        assert isinstance(handler, SlackAgentTurnHandler)
        return []

    resolve_business_tenants.side_effect = resolve_tenants
    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "worker"
        resolve_business_tenants.assert_called_once_with()


async def test_web_lifespan_skips_background_workers(monkeypatch):
    monkeypatch.delenv("AGENTFLOW_INSTALLATION_ID", raising=False)
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    app, resolve_business_tenants, worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="web")

    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "web"
        resolve_business_tenants.assert_not_called()
        assert app.state.worker_tasks == []
        for worker_loop in worker_loops:
            worker_loop.assert_not_called()


async def test_every_background_loop_is_supervised(monkeypatch):
    """ASYNC-3 / C27: each worker loop the lifespan starts is owned by ``supervise``, so a crash restarts it."""
    import asyncio

    from framework.workers.supervision import is_supervised

    app, _resolve_business_tenants, _worker_loops = _configure_lifespan_test(monkeypatch, worker_mode="worker")

    loops = 13
    cancelled = 0
    all_cancelled = asyncio.Event()

    async def forever(*_args, **_kwargs) -> None:
        # A loop finishes its cleanup only once every loop has been cancelled, so a shutdown that cancels the loops
        # one at a time cannot stop them; shutdown must cancel them all at once under one deadline (CQ-026).
        nonlocal cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled += 1
            if cancelled == loops:
                all_cancelled.set()
            await asyncio.wait_for(all_cancelled.wait(), timeout=1)
            raise

    for name in (
        "_run_heartbeat_monitor",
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
        assert len(app.state.worker_tasks) == loops
        assert all(is_supervised(task) for task in app.state.worker_tasks)
        assert {task for task in started if not task.done()} <= set(app.state.worker_tasks)
    assert all(task.cancelled() for task in app.state.worker_tasks)

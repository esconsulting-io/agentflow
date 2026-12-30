import asyncio
from collections.abc import Awaitable, Callable
import gc
import importlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
import pytest

from agentflow_core.app import lifespan as lifespan_module
from agentflow_core.slack import http_dispatcher
from agentflow_core.workers.supervision import is_supervised, supervise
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

    with pytest.raises(RuntimeError, match="WORKER_MODE must be explicitly set") as error:
        lifespan_module.resolve_worker_mode()

    assert environment not in str(error.value)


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


def _configure_lifespan_test(
    monkeypatch, *, worker_mode: str, worker_loop: Callable[[], Awaitable[object]] = asyncio.Future
) -> tuple[FastAPI, MagicMock, MagicMock]:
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

    # Keep real task ownership and cancellation, but don't run the workers' external I/O.
    start_worker = MagicMock(side_effect=lambda name, _factory: supervise(name, worker_loop))
    monkeypatch.setattr(lifespan_module, "start_observability", lambda: SimpleNamespace(name="none", notes=()))
    monkeypatch.setattr(lifespan_module, "customer_toolkits_enabled", lambda: False)
    monkeypatch.setattr(lifespan_module, "get_shared_http_client", lambda: None)
    monkeypatch.setattr(lifespan_module, "prewarm_provider_connections", no_async_work)
    # Infrastructure connections are tested by test_funder_runtime_lifecycle;
    # this fixture tests process-role scheduling and catalog initialization.
    monkeypatch.setattr("agentflow_core.budget.funder_runtime.start_funder_runtime", no_async_work)
    monkeypatch.setattr("agentflow_core.app.lifespan.start_funder_runtime", no_async_work)
    monkeypatch.setattr("agentflow_core.budget.funder_runtime.close_funder_runtime", no_async_work)
    monkeypatch.setattr("agentflow_core.app.lifespan.close_funder_runtime", no_async_work)
    monkeypatch.setattr(lifespan_module, "resolve_worker_mode", lambda: worker_mode)
    monkeypatch.setattr(lifespan_module, "database_configured", lambda: True)
    monkeypatch.setattr(lifespan_module, "resolve_business_tenants", resolve_business_tenants)
    monkeypatch.setattr(lifespan_module, "supervise", start_worker)
    monkeypatch.setattr(lifespan_module, "drain_background_tasks", no_async_work)
    monkeypatch.setattr(lifespan_module, "kb_registry", MagicMock())
    monkeypatch.setattr(lifespan_module, "ServiceRegistry", MagicMock(all=MagicMock(return_value={})))
    monkeypatch.setattr(lifespan_module, "close_mcp_sessions", no_async_work)
    monkeypatch.setattr(lifespan_module, "close_provider_metadata_client", no_async_work)
    monkeypatch.setattr(lifespan_module, "close_shared_http_client", no_async_work)
    monkeypatch.setattr("agentflow_core.extensions.shutdown.run_extension_shutdown_hooks", no_async_work)
    monkeypatch.setattr("agentflow_core.app.lifespan.run_extension_shutdown_hooks", no_async_work)
    monkeypatch.setattr("agentflow_core.config.settings.MCP_TOKEN_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr("agentflow_core.app.lifespan.MCP_TOKEN_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr("agentflow_core.bootstrap.startup.get_application", get_application)
    monkeypatch.setattr("agentflow_core.app.lifespan.get_application", get_application)
    monkeypatch.setattr("agentflow_core.extensions.loader.load_configured_extensions", lambda: None)
    monkeypatch.setattr("agentflow_core.app.lifespan.load_configured_extensions", lambda: None)
    monkeypatch.setattr(
        "agentflow_core.extensions.api_routes.mount_extension_api_routers", lambda _app, **_kwargs: None
    )
    monkeypatch.setattr("agentflow_core.app.lifespan.mount_extension_api_routers", lambda _app, **_kwargs: None)
    monkeypatch.setattr("agentflow_core.tools.tool_pool.init_tool_pools", lambda: None)
    monkeypatch.setattr("agentflow_core.app.lifespan.init_tool_pools", lambda: None)
    monkeypatch.setattr("agentflow_core.tools.tool_pool.shutdown_tool_pools", no_async_work)
    monkeypatch.setattr("agentflow_core.app.lifespan.shutdown_tool_pools", no_async_work)
    monkeypatch.setattr("agentflow_core.streaming.capacity.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("agentflow_core.app.lifespan.mark_sse_shutting_down", lambda: None)
    monkeypatch.setattr("agentflow_core.app.endpoints.shared.set_agent_registry", lambda _registry: None)
    monkeypatch.setattr("agentflow_core.app.lifespan.set_agent_registry", lambda _registry: None)
    monkeypatch.setattr(lifespan_module, "get_sandbox_worker_pool", MagicMock())
    return FastAPI(), resolve_business_tenants, start_worker


async def test_worker_lifespan_initializes_tenant_discovery_before_serving(monkeypatch):
    app, resolve_business_tenants, _ = _configure_lifespan_test(monkeypatch, worker_mode="worker")
    monkeypatch.setattr(http_dispatcher.slack_turn_handler_factory_slot, "value", None)

    def resolve_tenants() -> list[str]:
        from agentflow_core.slack.turn_handler import SlackAgentTurnHandler

        factory = http_dispatcher.slack_turn_handler_factory_slot.value
        assert factory is not None
        handler = factory(tenant_id="tenant-a", slack_client_factory=MagicMock(), integration_service=MagicMock())
        assert isinstance(handler, SlackAgentTurnHandler)
        return []

    resolve_business_tenants.side_effect = resolve_tenants
    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "worker"
        resolve_business_tenants.assert_called_once_with()


def test_startup_heap_is_exempt_from_later_collections_and_frozen_once():
    was_frozen = gc.get_freeze_count() > 0
    gc.unfreeze()
    try:
        loaded_at_startup = [object()]
        lifespan_module.freeze_startup_heap()
        created_later = [object()]
        lifespan_module.freeze_startup_heap()

        tracked = {id(candidate) for candidate in gc.get_objects()}
        assert id(loaded_at_startup) not in tracked
        assert id(created_later) in tracked
    finally:
        if not was_frozen:
            gc.unfreeze()


async def test_startup_heap_is_frozen_before_workers_start(monkeypatch):
    app, _, start_worker = _configure_lifespan_test(monkeypatch, worker_mode="worker")
    workers_started_at_freeze = []
    monkeypatch.setattr(
        lifespan_module, "freeze_startup_heap", lambda: workers_started_at_freeze.append(start_worker.call_count)
    )

    async with lifespan_module.lifespan(app):
        assert workers_started_at_freeze == [0]
        assert start_worker.call_count > 0


async def test_web_lifespan_prepares_python_without_starting_background_jobs(monkeypatch, tmp_path):
    monkeypatch.setattr(lifespan_module, "resolve_pyodide_dir", lambda: str(tmp_path))
    monkeypatch.setattr(lifespan_module, "sugarbun_runtime_ready", lambda: True)
    monkeypatch.delenv("AGENTFLOW_INSTALLATION_ID", raising=False)
    monkeypatch.setattr(lifespan_module.settings, "ENVIRONMENT", "production")
    app, resolve_business_tenants, start_worker = _configure_lifespan_test(monkeypatch, worker_mode="web")

    async with lifespan_module.lifespan(app):
        assert app.state.worker_mode == "web"
        lifespan_module.get_sandbox_worker_pool.return_value.prewarm.assert_called_once_with()
        resolve_business_tenants.assert_not_called()
        assert app.state.worker_tasks == []
        start_worker.assert_not_called()


@pytest.mark.parametrize("worker_mode", ["worker", "both"])
async def test_every_background_loop_is_supervised(monkeypatch, worker_mode):
    """ASYNC-3 / C27: each worker loop the lifespan starts is owned by ``supervise``, so a crash restarts it."""
    expected_workers = {
        "workers.tenant_provisioning",
        "workers.heartbeat_monitor",
        "workers.tenant_discovery",
        "workers.batch",
        "workers.approval_cleanup",
        "workers.expired_cache_cleanup",
        "workers.scheduled_jobs",
        "workers.funder_recovery",
        "workers.financial_projection",
        "workers.outbox",
        "workers.conversation_run_reaper",
        "workers.mcp_token_refresh",
        "workers.mcp_projection_refresh",
    }
    cancelled = 0
    all_cancelled = asyncio.Event()

    async def forever() -> None:
        # A loop finishes its cleanup only once every loop has been cancelled, so a shutdown that cancels the loops
        # one at a time cannot stop them; shutdown must cancel them all at once under one deadline (CQ-026).
        nonlocal cancelled
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled += 1
            if cancelled == len(expected_workers):
                all_cancelled.set()
            await asyncio.wait_for(all_cancelled.wait(), timeout=1)
            raise

    app, _, _ = _configure_lifespan_test(monkeypatch, worker_mode=worker_mode, worker_loop=forever)
    monkeypatch.setattr(lifespan_module, "REDIS_URL", "redis://unused")
    monkeypatch.setattr(lifespan_module, "MCP_TOOL_PROJECTION_REFRESH_WORKER_ENABLED", True)
    monkeypatch.setattr(lifespan_module.settings, "AGENTFLOW_TENANT_PROVISIONING_WORKER_ENABLED", True)

    before = asyncio.all_tasks()
    async with lifespan_module.lifespan(app):
        await asyncio.sleep(0)
        started = asyncio.all_tasks() - before - {asyncio.current_task(), app.state.prewarm_task}
        assert app.state.worker_mode == worker_mode
        assert len(app.state.worker_tasks) == len(expected_workers)
        assert {task.get_name() for task in app.state.worker_tasks} == expected_workers
        assert all(is_supervised(task) for task in app.state.worker_tasks)
        assert {task for task in started if not task.done()} <= set(app.state.worker_tasks)
    assert all(task.cancelled() for task in app.state.worker_tasks)
    assert cancelled == len(expected_workers)


def test_the_server_module_collects_garbage_once_the_application_is_imported(monkeypatch):
    """``main.py`` switches the collector off for its imports; left off, the server's memory would only grow."""
    monkeypatch.delitem(sys.modules, "agentflow_core.main", raising=False)
    collecting_while_importing = []
    application = types.ModuleType("agentflow_core.app.asgi")
    application.__getattr__ = lambda name: collecting_while_importing.append(gc.isenabled()) if name == "app" else None
    monkeypatch.setitem(sys.modules, "agentflow_core.app.asgi", application)

    importlib.import_module("agentflow_core.main")

    assert set(collecting_while_importing) == {False}
    assert gc.isenabled()


async def test_shutdown_drains_loaded_client_pools_without_legacy_module_keys(monkeypatch):
    from agentflow_core.bundled.tools.research import url_context
    from agentflow_core.integrations import web_search_client

    for module in (web_search_client, url_context):
        monkeypatch.setitem(sys.modules, f"renamed.{module.__name__}", module)
        monkeypatch.delitem(sys.modules, module.__name__)

    client = web_search_client.get_web_search_http_client()
    session = url_context._get_pooled_session()
    try:
        await lifespan_module._close_shared_http_client()
        assert client.is_closed
        assert session.closed
    finally:
        await web_search_client.close_web_search_http_clients()
        await url_context.close_url_context_sessions()

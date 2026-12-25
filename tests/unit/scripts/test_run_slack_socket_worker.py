import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import uuid

from psycopg import OperationalError
from psycopg.errors import InvalidPassword
import pytest

from agentflow_core.scripts import run_slack_socket_worker
from agentflow_core.slack import actions
from agentflow_core.slack.slack_integration_service import SlackAppNotConfiguredError


@pytest.fixture
def no_slack_actions():
    with actions.isolated_slack_actions_for_testing():
        yield


@pytest.mark.usefixtures("no_slack_actions")
async def test_cold_start_has_extension_actions_available_to_socket_workers(monkeypatch):

    async def choose(_context):
        return None

    def load_extensions():
        actions.register_slack_action("example.choose", choose)

    async def supervise():
        assert actions.get_slack_action_handler("example.choose") is choose

    monkeypatch.setattr(run_slack_socket_worker, "load_configured_extensions", load_extensions)
    monkeypatch.setattr(run_slack_socket_worker, "_supervise_socket_workers", supervise)
    assert await run_slack_socket_worker._main() == 0


def test_resolve_app_token_prefers_tenant_app_token(monkeypatch):
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-legacy")

    assert (
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token="xapp-tenant",
        )
        == "xapp-tenant"
    )


def test_resolve_app_token_rejects_legacy_settings_fallback(monkeypatch):
    monkeypatch.setenv("SLACK_APP_TOKEN", "  xapp-legacy  ")

    with pytest.raises(
        run_slack_socket_worker.SlackSocketTenantDormantError,
        match="Slack Socket Mode app token is not configured for tenant 'tenant_a'",
    ):
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token=None,
        )


def test_resolve_app_token_requires_a_configured_token(monkeypatch):
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    with pytest.raises(
        run_slack_socket_worker.SlackSocketTenantDormantError,
        match="Slack Socket Mode app token is not configured for tenant 'tenant_a'",
    ):
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token=None,
        )


def test_discover_socket_mode_tenants_uses_business_tenant_resolver(monkeypatch):
    monkeypatch.setattr(run_slack_socket_worker, "resolve_business_tenants", lambda: ["tenant_a", "tenant_b"])

    assert run_slack_socket_worker._discover_socket_mode_tenants() == ["tenant_a", "tenant_b"]


async def test_load_tenant_socket_tokens_uses_enabled_installation_bot_token():
    class FakeIntegrationService:
        async def get_app_credentials(self, *, tenant_id):
            assert tenant_id == "tenant_a"
            return SimpleNamespace(app_token="  xapp-tenant  ")

        async def list_installations(self, *, tenant_id, include_disabled):
            assert tenant_id == "tenant_a"
            assert include_disabled is False
            return [SimpleNamespace(slack_team_id="T123")]

        async def get_installation_tokens(self, *, tenant_id, slack_team_id):
            assert tenant_id == "tenant_a"
            assert slack_team_id == "T123"
            return SimpleNamespace(bot_token="  xoxb-tenant  ")

    tokens = await run_slack_socket_worker._load_tenant_socket_tokens(
        tenant_id="tenant_a",
        integration_service=FakeIntegrationService(),
    )

    assert tokens.app_token == "xapp-tenant"
    assert tokens.bot_token == "xoxb-tenant"
    assert tokens.slack_team_id == "T123"


async def test_load_tenant_socket_tokens_requires_enabled_installation():
    class FakeIntegrationService:
        async def get_app_credentials(self, *, tenant_id):
            return SimpleNamespace(app_token="xapp-tenant")

        async def list_installations(self, *, tenant_id, include_disabled):
            return []

    with pytest.raises(
        run_slack_socket_worker.SlackSocketTenantDormantError,
        match="Slack app is not installed for tenant 'tenant_a'",
    ):
        await run_slack_socket_worker._load_tenant_socket_tokens(
            tenant_id="tenant_a",
            integration_service=FakeIntegrationService(),
        )


async def test_load_tenant_socket_tokens_treats_missing_app_credentials_as_dormant():
    class FakeIntegrationService:
        async def get_app_credentials(self, *, tenant_id):
            raise SlackAppNotConfiguredError("Slack app credentials are not configured for this tenant.")

    with pytest.raises(
        run_slack_socket_worker.SlackSocketTenantDormantError,
        match="Slack app credentials are not configured for this tenant",
    ):
        await run_slack_socket_worker._load_tenant_socket_tokens(
            tenant_id="tenant_a",
            integration_service=FakeIntegrationService(),
        )


async def test_run_tenant_socket_worker_passes_tenant_bot_token(monkeypatch):
    captured: dict[str, object] = {}
    queued = AsyncMock()
    bot_id = uuid.uuid4()
    monkeypatch.setattr(run_slack_socket_worker, "queue_slack_turn", queued)

    async def fake_load_tenant_socket_tokens(*, tenant_id, integration_service):
        assert tenant_id == "tenant_a"
        return run_slack_socket_worker.SlackSocketTenantTokens(
            app_token="xapp-tenant",
            bot_token="xoxb-tenant",
            slack_team_id="T123",
        )

    async def fake_run_bolt_socket_mode_worker(**kwargs):
        captured.update(kwargs)
        raise asyncio.CancelledError()

    monkeypatch.setattr(run_slack_socket_worker, "_load_tenant_socket_tokens", fake_load_tenant_socket_tokens)
    monkeypatch.setattr(run_slack_socket_worker, "run_bolt_socket_mode_worker", fake_run_bolt_socket_mode_worker)

    with pytest.raises(asyncio.CancelledError):
        await run_slack_socket_worker._run_tenant_socket_worker(
            tenant_id="tenant_a",
            integration_service=SimpleNamespace(
                bot_id=bot_id, require_bot=AsyncMock(return_value=SimpleNamespace(commands=[]))
            ),
            dispatcher=object(),
        )

    assert captured["app_token"] == "xapp-tenant"
    assert captured["bot_token"] == "xoxb-tenant"

    from agentflow_core.slack.events import normalize_slack_event

    payload = {
        "type": "event_callback",
        "api_app_id": "A123",
        "team_id": "T123",
        "event_id": "Ev123",
        "event": {
            "type": "message",
            "channel_type": "im",
            "channel": "D123",
            "user": "U123",
            "text": "hello",
            "ts": "1.2",
        },
    }
    turn = normalize_slack_event(payload)
    assert turn is not None
    await captured["turn_handler"](turn)
    queued.assert_awaited_once()
    request = queued.call_args.kwargs["request"]
    assert request.bot_id == bot_id
    assert request.kind == "event"
    assert request.payload == payload
    assert queued.call_args.kwargs["delivery_id"] == "Ev123"


async def test_run_tenant_socket_worker_logs_dormant_state_once_and_activates_without_restart(monkeypatch):
    attempts = 0
    sleep_delays: list[int] = []
    mock_logger = Mock()

    async def fake_load_tenant_socket_tokens(*, tenant_id, integration_service):
        nonlocal attempts
        attempts += 1
        if attempts <= 2:
            raise run_slack_socket_worker.SlackSocketTenantDormantError("Slack app credentials are not configured.")
        return run_slack_socket_worker.SlackSocketTenantTokens(
            app_token="xapp-tenant",
            bot_token="xoxb-tenant",
            slack_team_id="T123",
        )

    async def fake_sleep(delay):
        sleep_delays.append(delay)

    async def fake_run_bolt_socket_mode_worker(**_kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(run_slack_socket_worker, "_load_tenant_socket_tokens", fake_load_tenant_socket_tokens)
    monkeypatch.setattr(run_slack_socket_worker, "run_bolt_socket_mode_worker", fake_run_bolt_socket_mode_worker)
    monkeypatch.setattr(run_slack_socket_worker.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(run_slack_socket_worker, "logger", mock_logger)
    monkeypatch.setattr(run_slack_socket_worker.settings, "SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS", 47)

    with pytest.raises(asyncio.CancelledError):
        await run_slack_socket_worker._run_tenant_socket_worker(
            tenant_id="tenant_a",
            integration_service=SimpleNamespace(require_bot=AsyncMock(return_value=SimpleNamespace(commands=[]))),
            dispatcher=object(),
        )

    assert attempts == 3
    assert sleep_delays == [47, 47]
    mock_logger.warning.assert_not_called()
    dormant_logs = [
        call
        for call in mock_logger.info.call_args_list
        if call.kwargs.get("event") == "slack_socket_worker_tenant_dormant"
    ]
    assert len(dormant_logs) == 1
    assert any(
        call.kwargs.get("event") == "slack_socket_worker_tenant_start" for call in mock_logger.info.call_args_list
    )


async def test_run_tenant_socket_worker_keeps_invalid_configuration_as_warning(monkeypatch):
    mock_logger = Mock()

    async def fake_load_tenant_socket_tokens(*, tenant_id, integration_service):
        raise run_slack_socket_worker.SlackSocketTenantConfigError("Slack app credential could not be decrypted.")

    async def cancel_after_warning(_delay):
        raise asyncio.CancelledError()

    monkeypatch.setattr(run_slack_socket_worker, "_load_tenant_socket_tokens", fake_load_tenant_socket_tokens)
    monkeypatch.setattr(run_slack_socket_worker.asyncio, "sleep", cancel_after_warning)
    monkeypatch.setattr(run_slack_socket_worker, "logger", mock_logger)

    with pytest.raises(asyncio.CancelledError):
        await run_slack_socket_worker._run_tenant_socket_worker(
            tenant_id="tenant_a",
            integration_service=SimpleNamespace(require_bot=AsyncMock(return_value=SimpleNamespace(commands=[]))),
            dispatcher=object(),
        )

    mock_logger.warning.assert_called_once_with(
        "Slack Socket Mode tenant configuration is incomplete; retrying",
        event="slack_socket_worker_tenant_config_missing",
        data={
            "tenant_id": "tenant_a",
            "reason": "Slack app credential could not be decrypted.",
            "retry_delay_seconds": run_slack_socket_worker.settings.SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS,
        },
    )


async def test_supervisor_isolates_multiple_bots_in_one_tenant_and_cancels_them_on_shutdown(monkeypatch):
    started = set()
    stopped = set()
    first, second = uuid.uuid4(), uuid.uuid4()
    bots = [SimpleNamespace(id=id, is_active=True, updated_at=datetime.now(timezone.utc)) for id in [first, second]]
    all_started = asyncio.Event()

    async def worker(*, tenant_id, integration_service, dispatcher):
        key = (tenant_id, integration_service.bot_id)
        started.add(key)
        if len(started) == 2:
            all_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.add(key)

    async def stop_after_start(_delay):
        await all_started.wait()
        raise asyncio.CancelledError

    service = SimpleNamespace(list_bots=AsyncMock(return_value=bots))

    def integration(bot_id=None):
        return service if bot_id is None else SimpleNamespace(bot_id=bot_id)

    monkeypatch.setattr(run_slack_socket_worker, "_discover_socket_mode_tenants", lambda: ["tenant_a"])
    monkeypatch.setattr(run_slack_socket_worker, "get_slack_integration_service", integration)
    monkeypatch.setattr(run_slack_socket_worker, "get_slack_http_dispatcher", lambda bot_id: bot_id)
    monkeypatch.setattr(run_slack_socket_worker, "_run_tenant_socket_worker", worker)
    monkeypatch.setattr(run_slack_socket_worker.asyncio, "sleep", stop_after_start)
    with pytest.raises(asyncio.CancelledError):
        await run_slack_socket_worker._supervise_socket_workers()
    assert started == {("tenant_a", first), ("tenant_a", second)}
    assert stopped == started


@pytest.fixture
def one_bot_per_tenant(monkeypatch):
    """Each discovered tenant has exactly one active bot, so tenant-level supervision assertions still apply."""
    revision = datetime.now(timezone.utc)

    class _Service:
        def __init__(self, bot_id=None):
            self.bot_id = bot_id

        async def list_bots(self, *, tenant_id):
            return [SimpleNamespace(id=uuid.uuid5(uuid.NAMESPACE_URL, tenant_id), is_active=True, updated_at=revision)]

    monkeypatch.setattr(run_slack_socket_worker, "get_slack_integration_service", lambda bot_id=None: _Service(bot_id))
    monkeypatch.setattr(run_slack_socket_worker, "get_slack_http_dispatcher", lambda bot_id: bot_id)


@pytest.mark.parametrize("error_type", [OperationalError, InvalidPassword])
async def test_supervisor_exits_on_repeated_discovery_failure_and_drains_tenant_workers(
    one_bot_per_tenant, monkeypatch, error_type
):
    discoveries = 0
    stopped: list[str] = []
    real_sleep = asyncio.sleep

    def discover():
        nonlocal discoveries
        discoveries += 1
        if discoveries == 1:
            return ["tenant_a", "tenant_b"]
        raise error_type("private database diagnostic")

    async def tenant_worker(*, tenant_id, integration_service, dispatcher):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.append(tenant_id)

    async def next_cycle(_delay):
        # An unchanged supervisor retries forever; stop after three failures.
        if discoveries >= 4:
            raise AssertionError("repeated discovery failures must terminate the supervisor")
        await real_sleep(0)

    monkeypatch.setattr(run_slack_socket_worker, "_discover_socket_mode_tenants", discover)
    monkeypatch.setattr(run_slack_socket_worker, "_run_tenant_socket_worker", tenant_worker)
    monkeypatch.setattr(run_slack_socket_worker.asyncio, "sleep", next_cycle)

    with pytest.raises(RuntimeError, match="task replacement is required to reload credentials") as error:
        await run_slack_socket_worker._supervise_socket_workers()

    assert discoveries == 4
    assert sorted(stopped) == ["tenant_a", "tenant_b"]
    assert "private database diagnostic" not in str(error.value)


@pytest.mark.parametrize("failures_before_success", [1, 2])
@pytest.mark.parametrize("discovered_tenants", [[], ["tenant_a"]])
async def test_supervisor_retries_transient_discovery_failure_and_resets_budget(
    one_bot_per_tenant, monkeypatch, failures_before_success, discovered_tenants
):
    discoveries = 0
    started: list[str] = []
    delays: list[int] = []
    real_sleep = asyncio.sleep

    def discover():
        nonlocal discoveries
        discoveries += 1
        if discoveries % (failures_before_success + 1):
            raise ConnectionError("temporary network failure")
        return discovered_tenants

    async def tenant_worker(*, tenant_id, integration_service, dispatcher):
        started.append(tenant_id)
        await asyncio.Event().wait()

    async def next_cycle(delay):
        delays.append(delay)
        await real_sleep(0)
        if discoveries == 2 * (failures_before_success + 1):
            raise asyncio.CancelledError

    monkeypatch.setattr(run_slack_socket_worker, "_discover_socket_mode_tenants", discover)
    monkeypatch.setattr(run_slack_socket_worker, "_run_tenant_socket_worker", tenant_worker)
    monkeypatch.setattr(run_slack_socket_worker.asyncio, "sleep", next_cycle)

    with pytest.raises(asyncio.CancelledError):
        await run_slack_socket_worker._supervise_socket_workers()

    assert discoveries == 2 * (failures_before_success + 1)
    assert started == discovered_tenants * 2
    expected_delay = run_slack_socket_worker.settings.SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS
    assert delays == [expected_delay] * discoveries

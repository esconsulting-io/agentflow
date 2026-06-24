import asyncio

import pytest

from scripts import run_slack_socket_worker

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
        run_slack_socket_worker.SlackSocketTenantConfigError,
        match="Slack Socket Mode app token is not configured for tenant 'tenant_a'",
    ):
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token=None,
        )


def test_resolve_app_token_requires_a_configured_token(monkeypatch):
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    with pytest.raises(
        run_slack_socket_worker.SlackSocketTenantConfigError,
        match="Slack Socket Mode app token is not configured for tenant 'tenant_a'",
    ):
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token=None,
        )


def test_discover_socket_mode_tenants_uses_standard_tenant_resolver(monkeypatch):
    monkeypatch.setattr(run_slack_socket_worker, "resolve_tenants", lambda: ["tenant_a", "tenant_b"])

    assert run_slack_socket_worker._discover_socket_mode_tenants() == ["tenant_a", "tenant_b"]


@pytest.mark.asyncio
async def test_supervisor_starts_discovered_tenant_workers(monkeypatch):
    started: list[str] = []
    real_sleep = asyncio.sleep

    async def fake_run_tenant_socket_worker(*, tenant_id, integration_service, dispatcher):
        started.append(tenant_id)
        await asyncio.Event().wait()

    async def fast_sleep(_delay):
        await real_sleep(0)
        raise asyncio.CancelledError

    monkeypatch.setattr(run_slack_socket_worker, "_discover_socket_mode_tenants", lambda: ["tenant_a", "tenant_b"])
    monkeypatch.setattr(run_slack_socket_worker, "_run_tenant_socket_worker", fake_run_tenant_socket_worker)
    monkeypatch.setattr(run_slack_socket_worker.asyncio, "sleep", fast_sleep)

    with pytest.raises(asyncio.CancelledError):
        await run_slack_socket_worker._supervise_socket_workers(
            integration_service=object(),
            dispatcher=object(),
        )

    assert started == ["tenant_a", "tenant_b"]

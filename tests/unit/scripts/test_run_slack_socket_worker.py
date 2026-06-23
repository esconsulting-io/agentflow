from unittest.mock import Mock

import pytest

from scripts import run_slack_socket_worker

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_resolve_app_token_prefers_tenant_app_token(monkeypatch):
    monkeypatch.setattr(run_slack_socket_worker.settings, "SLACK_APP_TOKEN", "xapp-legacy")

    assert (
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token="xapp-tenant",
        )
        == "xapp-tenant"
    )


def test_resolve_app_token_uses_legacy_settings_fallback(monkeypatch):
    warning = Mock()
    monkeypatch.setattr(run_slack_socket_worker.settings, "SLACK_APP_TOKEN", "  xapp-legacy  ")
    monkeypatch.setattr(run_slack_socket_worker.logger, "warning", warning)

    assert (
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token=None,
        )
        == "xapp-legacy"
    )
    warning.assert_called_once()


def test_resolve_app_token_requires_a_configured_token(monkeypatch):
    monkeypatch.setattr(run_slack_socket_worker.settings, "SLACK_APP_TOKEN", None)

    with pytest.raises(RuntimeError, match="Slack app token is not configured for this tenant"):
        run_slack_socket_worker._resolve_app_token(
            tenant_id="tenant_a",
            tenant_app_token=None,
        )

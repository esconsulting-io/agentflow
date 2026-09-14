from __future__ import annotations

import pytest

from framework.observability.datadog_monitors import (
    ALERT_ROUTE_ENV_VAR,
    MANAGED_TAG,
    MonitorTarget,
    background_maintenance_monitors,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]

TARGET = MonitorTarget(deployment="customer-a", environment="production", service="agentflow-worker")


def test_monitor_family_separates_background_failure_modes_and_scopes_them_to_the_deployment() -> None:
    monitors = background_maintenance_monitors(TARGET, alert_route="@customer-a-agentflow-alerts")

    assert [monitor.managed_id.split("-customer-a-production-agentflow-worker-")[0] for monitor in monitors] == [
        "agentflow-background-worker-error-storm",
        "agentflow-memory-maintenance-error-rate",
        "agentflow-wiki-maintenance-error-rate",
        "agentflow-maintenance-budget-exhausted",
        "agentflow-maintenance-claims-stuck",
    ]
    assert len({monitor.managed_id for monitor in monitors}) == 5
    assert monitors[0].query == (
        'logs("service:agentflow-worker env:production status:error").index("*").rollup("count").last("10m") >= 100'
    )
    assert "deployment:" not in monitors[0].query
    assert all(
        "deployment:customer-a" in monitor.query
        and "env:production" in monitor.query
        and "service:agentflow-worker" in monitor.query
        for monitor in monitors[1:]
    )
    assert all("deployment:customer-a" in monitor.tags and MANAGED_TAG in monitor.tags for monitor in monitors)


def test_tenant_conditions_group_by_tenant_without_treating_idle_maintenance_as_failure() -> None:
    monitors = background_maintenance_monitors(TARGET, alert_route="@customer-a-agentflow-alerts")

    assert all(monitor.options.notify_no_data is False for monitor in monitors)
    assert all(monitor.options.renotify_interval == 0 for monitor in monitors)
    assert all("by {tenant}" in monitor.query for monitor in monitors[1:])
    assert "User chat remains available" in monitors[3].message
    assert "does not authorize replay" in monitors[4].message


@pytest.mark.parametrize(
    ("target", "message"),
    [
        (MonitorTarget("", "production", "agentflow-worker"), "deployment must not be empty"),
        (MonitorTarget("customer-a", "", "agentflow-worker"), "environment must not be empty"),
        (MonitorTarget("customer-a", "production", ""), "service must not be empty"),
        (MonitorTarget("customer a", "production", "agentflow-worker"), "deployment must contain only"),
    ],
)
def test_monitor_target_rejects_missing_identity(target: MonitorTarget, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        background_maintenance_monitors(target, alert_route="@customer-a-agentflow-alerts")


def test_monitor_rendering_requires_and_applies_an_explicit_notification_route() -> None:
    with pytest.raises(ValueError, match=ALERT_ROUTE_ENV_VAR):
        background_maintenance_monitors(TARGET, alert_route=" ")

    monitors = background_maintenance_monitors(TARGET, alert_route="@customer-a-agentflow-alerts")
    assert all("@customer-a-agentflow-alerts" in monitor.message for monitor in monitors)

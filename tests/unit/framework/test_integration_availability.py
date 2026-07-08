from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.integrations import availability
from framework.integrations.availability import (
    IntegrationAvailability,
    clear_integration_availability_resolvers,
    filter_required_integration_tools,
    get_integration_availability,
    register_integration_availability_resolver,
    resolve_required_integration_api_key,
)
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    IntegrationFieldStatus,
    IntegrationStatus,
)
from framework.tools.integration_dependencies import ToolIntegrationDependency

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clear_custom_resolvers() -> None:
    clear_integration_availability_resolvers()


def _status_for(
    integration_id: str,
    *,
    tenant_fields: set[str] | None = None,
    platform_fields: set[str] | None = None,
) -> IntegrationStatus:
    spec = INTEGRATION_SPECS[integration_id]
    tenant_fields = tenant_fields or set()
    platform_fields = platform_fields or set()
    fields = tuple(
        IntegrationFieldStatus(
            field_id=field.field_id,
            key_id=field.key_id,
            display_name=field.display_name,
            description=field.description,
            tenant_configured=field.field_id in tenant_fields,
            platform_configured=field.field_id in platform_fields,
            last_four="1234" if field.field_id in tenant_fields else None,
        )
        for field in spec.fields
    )
    return IntegrationStatus(
        integration_id=spec.integration_id,
        display_name=spec.display_name,
        category=spec.category,
        description=spec.description,
        status="configured" if tenant_fields or platform_fields else "unconfigured",
        is_active=bool(tenant_fields),
        last_tested_at=None,
        last_test_error=None,
        fields=fields,
    )


def _install_status_service(monkeypatch: pytest.MonkeyPatch, statuses: list[IntegrationStatus]) -> AsyncMock:
    service = AsyncMock()
    service.list_integration_status = AsyncMock(return_value=statuses)
    monkeypatch.setattr(availability, "get_tenant_external_api_key_service", lambda: service)
    return service


async def test_get_integration_availability_uses_platform_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    service = _install_status_service(monkeypatch, [_status_for("perplexity", platform_fields={"api_key"})])

    result = await get_integration_availability("perplexity", tenant_id="tenant-a")

    assert result.configured is True
    assert result.source == "platform"
    assert result.reason is None
    service.list_integration_status.assert_awaited_once_with("tenant-a")


async def test_get_integration_availability_counts_optional_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_status_service(
        monkeypatch,
        [_status_for("reddit", platform_fields={"client_id", "client_secret"})],
    )

    result = await get_integration_availability("reddit", tenant_id="tenant-a")

    assert result.configured is True
    assert result.source == "platform"


async def test_filter_required_integration_tools_hides_unconfigured_required_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_status_service(monkeypatch, [_status_for("perplexity")])
    tools = [
        SimpleNamespace(name="search_web"),
        SimpleNamespace(name="deep_research"),
        SimpleNamespace(name="company_news"),
        SimpleNamespace(name="resolve_users"),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["company_news", "resolve_users"]


async def test_filter_required_integration_tools_keeps_required_tools_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_status_service(monkeypatch, [_status_for("perplexity", tenant_fields={"api_key"})])
    tools = [
        SimpleNamespace(name="search_web"),
        SimpleNamespace(name="deep_research"),
        SimpleNamespace(name="company_news"),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["search_web", "deep_research", "company_news"]


async def test_filter_required_integration_tools_ignores_declared_dependencies_until_rollout_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_status_service(monkeypatch, [_status_for("perplexity")])
    tools = [
        SimpleNamespace(
            name="declared_search",
            integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
        ),
        SimpleNamespace(name="resolve_users"),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["declared_search", "resolve_users"]


async def test_filter_required_integration_tools_uses_declared_dependencies_when_rollout_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    _install_status_service(monkeypatch, [_status_for("perplexity")])
    tools = [
        SimpleNamespace(
            name="declared_search",
            integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
        ),
        SimpleNamespace(name="resolve_users"),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["resolve_users"]


async def test_filter_required_integration_tools_keeps_optional_declared_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    _install_status_service(monkeypatch, [_status_for("perplexity")])
    tools = [
        SimpleNamespace(
            name="company_news",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="perplexity", required=False, capability="web_search"),
            ),
        )
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["company_news"]


async def test_filter_required_integration_tools_keeps_native_declared_dependencies_without_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    service = _install_status_service(monkeypatch, [])
    tools = [
        SimpleNamespace(
            name="execute_sql",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="snowflake", capability="read_only_sql_execution"),
            ),
        )
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["execute_sql"]
    service.list_integration_status.assert_not_awaited()


async def test_filter_required_integration_tools_honors_custom_native_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)

    async def snowflake_unavailable(tenant_id: str | None) -> IntegrationAvailability:
        assert tenant_id == "tenant-a"
        return IntegrationAvailability(
            integration_id="snowflake",
            configured=False,
            source="none",
            status="unconfigured",
            reason="Snowflake is not configured.",
        )

    register_integration_availability_resolver("snowflake", snowflake_unavailable)
    tools = [
        SimpleNamespace(
            name="execute_sql",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="snowflake", capability="read_only_sql_execution"),
            ),
        )
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert filtered == []


async def test_resolve_required_integration_api_key_raises_tool_error_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_status_service(monkeypatch, [_status_for("perplexity")])
    resolver = AsyncMock(return_value="should-not-be-used")
    monkeypatch.setattr(availability, "resolve_external_api_key", resolver)

    with pytest.raises(ToolError) as excinfo:
        await resolve_required_integration_api_key(
            "perplexity",
            integration_id="perplexity",
            tool_name="search_web",
            display_name="Perplexity",
            tenant_id="tenant-a",
        )

    assert excinfo.value.error_type == "INTEGRATION_NOT_CONFIGURED"
    assert excinfo.value.tool_name == "search_web"
    resolver.assert_not_awaited()


async def test_resolve_required_integration_api_key_returns_resolved_key_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_status_service(monkeypatch, [_status_for("perplexity", platform_fields={"api_key"})])
    resolver = AsyncMock(return_value="platform-pplx")
    monkeypatch.setattr(availability, "resolve_external_api_key", resolver)

    api_key = await resolve_required_integration_api_key(
        "perplexity",
        integration_id="perplexity",
        tool_name="search_web",
        display_name="Perplexity",
        tenant_id="tenant-a",
    )

    assert api_key == "platform-pplx"
    resolver.assert_awaited_once_with("perplexity", tenant_id="tenant-a")

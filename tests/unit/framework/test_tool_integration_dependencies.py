from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from framework.services.tenant_external_api_key_service import IntegrationFieldStatus, IntegrationStatus
from framework.tools.integration_dependencies import (
    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    ToolIntegrationDependency,
    integration_dependencies_to_dicts,
    resolve_tool_integration_availability,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _StatusService:
    def __init__(self, statuses: list[IntegrationStatus]) -> None:
        self.statuses = statuses
        self.tenant_ids: list[str | None] = []

    async def list_integration_status(self, tenant_id: str | None) -> list[IntegrationStatus]:
        self.tenant_ids.append(tenant_id)
        return self.statuses


def _status(
    integration_id: str,
    *fields: IntegrationFieldStatus,
    display_name: str | None = None,
) -> IntegrationStatus:
    return IntegrationStatus(
        integration_id=integration_id,
        display_name=display_name or integration_id,
        category="test",
        description=f"{integration_id} test status",
        status="configured",
        is_active=True,
        last_tested_at=None,
        last_test_error=None,
        fields=tuple(fields),
    )


def _field(
    field_id: str,
    *,
    key_id: str,
    tenant_configured: bool = False,
    platform_configured: bool = False,
) -> IntegrationFieldStatus:
    return IntegrationFieldStatus(
        field_id=field_id,
        key_id=key_id,
        display_name=field_id,
        description=f"{field_id} field",
        tenant_configured=tenant_configured,
        platform_configured=platform_configured,
        last_four="1234" if tenant_configured else None,
    )


def test_integration_dependency_serializer_ignores_legacy_mock_attributes() -> None:
    assert integration_dependencies_to_dicts(Mock()) == []


def test_snowflake_dependency_is_catalog_visible_without_external_key_projection() -> None:
    dependency = ToolIntegrationDependency(provider_id="snowflake", capability="read_only_sql_execution")

    assert dependency.to_dict() == {
        "provider_id": "snowflake",
        "required": True,
        "visibility": "catalog",
        "capability": "read_only_sql_execution",
    }


@pytest.mark.asyncio
async def test_required_dependency_is_available_when_platform_key_resolves() -> None:
    tool = SimpleNamespace(
        name="search_web",
        integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
    )
    service = _StatusService(
        [
            _status(
                "perplexity",
                _field("api_key", key_id="perplexity", platform_configured=True),
            )
        ]
    )

    availability = await resolve_tool_integration_availability(tool, "tenant-a", service=service)

    assert service.tenant_ids == ["tenant-a"]
    assert availability.available is True
    assert availability.missing_required_provider_ids == ()
    assert availability.dependencies[0].configured is True
    assert availability.dependencies[0].available is True
    assert availability.dependencies[0].source == "platform"
    assert availability.dependencies[0].missing_fields == ()
    assert availability.to_dict()["dependencies"][0]["fields"] == [
        {"field_id": "api_key", "required": True, "configured": True, "source": "platform"}
    ]
    assert "1234" not in str(availability.to_dict())


@pytest.mark.asyncio
async def test_required_reddit_dependency_reports_missing_required_field() -> None:
    tool = SimpleNamespace(
        name="search_company_reddit",
        integration_dependencies=(ToolIntegrationDependency(provider_id="reddit", capability="social_discussions"),),
    )
    service = _StatusService(
        [
            _status(
                "reddit",
                _field("client_id", key_id="reddit_client_id", tenant_configured=True),
                _field("client_secret", key_id="reddit_client_secret"),
                _field("user_agent", key_id="reddit_user_agent"),
            )
        ]
    )

    availability = await resolve_tool_integration_availability(tool, "tenant-a", service=service)

    dependency = availability.dependencies[0]
    assert availability.available is False
    assert availability.missing_required_provider_ids == ("reddit",)
    assert dependency.configured is False
    assert dependency.available is False
    assert dependency.missing_fields == ("client_secret",)
    assert [field.to_dict() for field in dependency.fields] == [
        {"field_id": "client_id", "required": True, "configured": True, "source": "tenant"},
        {"field_id": "client_secret", "required": True, "configured": False, "source": "none"},
        {"field_id": "user_agent", "required": False, "configured": True, "source": "default"},
    ]


@pytest.mark.asyncio
async def test_optional_dependency_can_be_available_when_unconfigured() -> None:
    tool = SimpleNamespace(
        name="search_company_opencorporates",
        integration_dependencies=(
            ToolIntegrationDependency(
                provider_id="opencorporates",
                required=False,
                capability="company_registry",
            ),
        ),
    )
    service = _StatusService(
        [
            _status(
                "opencorporates",
                _field("api_key", key_id="opencorporates"),
            )
        ]
    )

    availability = await resolve_tool_integration_availability(tool, "tenant-a", service=service)

    dependency = availability.dependencies[0]
    assert availability.available is True
    assert availability.missing_required_provider_ids == ()
    assert dependency.configured is False
    assert dependency.available is True
    assert dependency.source == "none"
    assert dependency.missing_fields == ("api_key",)


@pytest.mark.asyncio
async def test_availability_can_exclude_runtime_only_dependencies() -> None:
    tool = SimpleNamespace(
        name="internal_tool",
        integration_dependencies=(
            ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
            ToolIntegrationDependency(
                provider_id="reddit",
                capability="social_discussions",
                visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
            ),
        ),
    )
    service = _StatusService(
        [
            _status("perplexity", _field("api_key", key_id="perplexity", platform_configured=True)),
            _status(
                "reddit",
                _field("client_id", key_id="reddit_client_id"),
                _field("client_secret", key_id="reddit_client_secret"),
                _field("user_agent", key_id="reddit_user_agent"),
            ),
        ]
    )

    all_dependencies = await resolve_tool_integration_availability(tool, "tenant-a", service=service)
    catalog_dependencies = await resolve_tool_integration_availability(
        tool,
        "tenant-a",
        include_runtime_only=False,
        service=service,
    )

    assert [dependency.provider_id for dependency in all_dependencies.dependencies] == ["perplexity", "reddit"]
    assert [dependency.provider_id for dependency in catalog_dependencies.dependencies] == ["perplexity"]


@pytest.mark.asyncio
async def test_managed_dependency_reports_no_external_key_fields() -> None:
    tool = SimpleNamespace(
        name="execute_sql",
        integration_dependencies=(
            ToolIntegrationDependency(provider_id="snowflake", capability="read_only_sql_execution"),
        ),
    )
    service = _StatusService([_status("snowflake")])

    availability = await resolve_tool_integration_availability(tool, "tenant-a", service=service)

    dependency = availability.dependencies[0]
    assert dependency.provider_id == "snowflake"
    assert dependency.configured is False
    assert dependency.available is False
    assert dependency.missing_fields == ()
    assert dependency.fields == ()

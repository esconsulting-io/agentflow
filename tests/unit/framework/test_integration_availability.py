from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.context.tool_context import ensure_request_cache, get_auth_principal, set_auth_principal
from framework.evals.context import eval_environment_scope, eval_environment_tool_catalog_scope, guard_business_egress
from framework.exceptions import ToolError
from framework.identity.principal import AuthenticatedPrincipal, PrincipalRef
from framework.integrations import availability
from framework.integrations.availability import (
    IntegrationAvailability,
    agent_available_for_integrations,
    build_tool_integration_availability_snapshot,
    clear_integration_availability_resolvers,
    filter_required_integration_tools,
    get_integration_availability,
    get_required_integration_ids_for_agent,
    get_tool_integration_availability,
    register_integration_availability_resolver,
    resolve_required_integration_api_key,
)
from framework.integrations.manifests import INTEGRATION_MANIFESTS
from framework.integrations.shared_grants import SharedIntegrationCapabilityGrant, SharedIntegrationGrant
from framework.services.tenant_external_api_key_service import (
    INTEGRATION_SPECS,
    IntegrationFieldStatus,
    IntegrationStatus,
)
from framework.tools.integration_dependencies import ToolIntegrationDependency, ToolIntegrationDependencyAvailability

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _clear_custom_resolvers() -> Iterator[None]:
    clear_integration_availability_resolvers()
    try:
        yield
    finally:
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


def _install_test_native_manifest(monkeypatch: pytest.MonkeyPatch) -> str:
    provider_id = "test_native"
    manifest = replace(
        INTEGRATION_MANIFESTS["slack_agent"],
        provider_id=provider_id,
        display_name="Test Native",
        auth_scheme="key_pair",
        credential_mode="managed_key_pair",
        capabilities=("query",),
        tool_bindings=(),
        agent_bindings=(),
    )
    monkeypatch.setitem(INTEGRATION_MANIFESTS, provider_id, manifest)
    return provider_id


def _install_shared_slack_availability(
    monkeypatch: pytest.MonkeyPatch,
    *,
    available_capabilities: set[str],
) -> tuple[AsyncMock, list[tuple[str, ...]]]:
    slack_service = AsyncMock()
    slack_service.get_app_settings = AsyncMock(
        return_value=SimpleNamespace(
            client_id_configured=False,
            client_secret_configured=False,
            signing_secret_configured=False,
        )
    )
    slack_service.list_installations = AsyncMock(return_value=[])
    monkeypatch.setattr(
        "framework.services.slack_integration_service.get_slack_integration_service",
        lambda: slack_service,
    )
    requested_capabilities: list[tuple[str, ...]] = []

    async def resolve_shared_grants(requirements, **_kwargs):
        requirement = tuple(requirements)[0]
        requested_capabilities.append(requirement.capabilities)
        capability_grants = tuple(
            SharedIntegrationCapabilityGrant(
                capability=capability,
                available=capability in available_capabilities,
                reason_code=None if capability in available_capabilities else "missing_scope",
            )
            for capability in requirement.capabilities
        )
        return (
            SharedIntegrationGrant(
                provider_id="slack",
                scope="user",
                owner_platform="contoso",
                available=all(capability.available for capability in capability_grants),
                capabilities=capability_grants,
                grant_ref="contoso:integration:123",
                management_url=None,
                reason_code=None if all(capability.available for capability in capability_grants) else "missing_scope",
            ),
        )

    monkeypatch.setattr(
        "framework.services.slack_integration_service.resolve_shared_integration_grants",
        resolve_shared_grants,
    )
    return slack_service, requested_capabilities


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
        SimpleNamespace(name="company_news"),
        SimpleNamespace(name="resolve_users"),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["company_news", "resolve_users"]


async def test_filter_required_integration_tools_hides_partial_required_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    _install_status_service(monkeypatch, [_status_for("reddit", tenant_fields={"client_id"})])
    tool = SimpleNamespace(
        name="search_company_reddit",
        integration_dependencies=(ToolIntegrationDependency(provider_id="reddit", capability="social_discussions"),),
    )

    filtered = await filter_required_integration_tools([tool], tenant_id="tenant-a")

    assert filtered == []


async def test_filter_required_integration_tools_keeps_required_tools_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_status_service(monkeypatch, [_status_for("perplexity", tenant_fields={"api_key"})])
    tools = [
        SimpleNamespace(name="search_web"),
        SimpleNamespace(name="company_news"),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["search_web", "company_news"]


async def test_slack_availability_is_batched_once_across_agent_and_tool_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slack_service, requested_capabilities = _install_shared_slack_availability(
        monkeypatch,
        available_capabilities=set(INTEGRATION_SPECS["slack_agent"].capabilities),
    )
    first_tools = [
        SimpleNamespace(
            name="list_slack_channels",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="slack_agent", capability="channels_read"),
            ),
        )
    ]
    later_tools = [
        SimpleNamespace(
            name="find_slack_users",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="users_read"),),
        ),
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
            ),
        ),
    ]

    assert await agent_available_for_integrations(
        "SlackAgent",
        parent_agent_name="MainAgent",
        tenant_id="tenant-a",
    )
    assert await filter_required_integration_tools(first_tools, tenant_id="tenant-a") == first_tools
    assert await filter_required_integration_tools(later_tools, tenant_id="tenant-a") == later_tools

    assert requested_capabilities == [
        (
            "channels_read",
            "users_read",
            "message_history",
            "message_search",
            "message_send",
            "reactions_write",
            "users_read_email",
            "im_write",
        )
    ]
    slack_service.get_app_settings.assert_awaited_once_with(tenant_id="tenant-a")
    slack_service.list_installations.assert_not_awaited()


async def test_filter_required_integration_tools_uses_declared_dependencies_by_default(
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

    assert [tool.name for tool in filtered] == ["resolve_users"]


async def test_filter_required_integration_tools_allows_declared_dependency_gating_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", False)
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
    provider_id = _install_test_native_manifest(monkeypatch)
    service = _install_status_service(monkeypatch, [])
    tools = [
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(ToolIntegrationDependency(provider_id=provider_id, capability="query"),),
        )
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["search_slack_messages"]
    service.list_integration_status.assert_not_awaited()


async def test_filter_required_integration_tools_honors_custom_native_resolver(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    provider_id = _install_test_native_manifest(monkeypatch)

    async def slack_unavailable(tenant_id: str | None) -> IntegrationAvailability:
        assert tenant_id == "tenant-a"
        return IntegrationAvailability(
            integration_id=provider_id,
            configured=False,
            source="none",
            status="unconfigured",
            reason="Slack is not configured.",
        )

    register_integration_availability_resolver(provider_id, slack_unavailable)
    tools = [
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(ToolIntegrationDependency(provider_id=provider_id, capability="query"),),
        )
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert filtered == []


async def test_filter_required_integration_tools_honors_declared_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    _install_shared_slack_availability(
        monkeypatch,
        available_capabilities={"message_send"},
    )
    tools = [
        SimpleNamespace(
            name="send_slack_message",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="message_send"),),
        ),
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
            ),
        ),
    ]

    filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")

    assert [tool.name for tool in filtered] == ["send_slack_message"]


@pytest.mark.parametrize("blocked_metadata", [False, True])
async def test_eval_catalog_bypasses_credentials_only_for_exact_mocked_tools(
    monkeypatch: pytest.MonkeyPatch,
    blocked_metadata: bool,
) -> None:
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    checked_dependencies: list[ToolIntegrationDependency] = []

    async def unavailable(dependency: ToolIntegrationDependency, *, tenant_id: str | None = None):
        _ = tenant_id
        checked_dependencies.append(dependency)
        if blocked_metadata:
            guard_business_egress(boundary="graphql_client", operation="IntegrationGrantAvailability")
        return ToolIntegrationDependencyAvailability(
            provider_id=dependency.provider_id,
            required=dependency.required,
            capability=dependency.capability,
            visibility=dependency.visibility,
            configured=False,
            available=False,
            source="none",
            missing_fields=(),
            fields=(),
        )

    monkeypatch.setattr(availability, "get_integration_dependency_availability", unavailable)
    tools = [
        SimpleNamespace(
            name="load_wiki",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="query"),),
        ),
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="query"),),
        ),
    ]

    with eval_environment_scope("demo"), eval_environment_tool_catalog_scope("demo"):
        filtered = await filter_required_integration_tools(tools, tenant_id="tenant-a")
        if blocked_metadata:

            async def blocked_integration(tenant_id: str | None) -> IntegrationAvailability:
                guard_business_egress(boundary="graphql_client", operation="IntegrationGrantAvailability")
                raise AssertionError("blocked metadata must not reach its provider")

            register_integration_availability_resolver("slack_agent", blocked_integration)
            assert not await agent_available_for_integrations(
                "SlackAgent", parent_agent_name="MainAgent", tenant_id="tenant-a"
            )
            assert await agent_available_for_integrations(
                "ResearchAgent", parent_agent_name="MainAgent", tenant_id="tenant-a"
            )

    assert [tool.name for tool in filtered] == ["load_wiki"]
    assert len(checked_dependencies) == 1


async def test_get_tool_integration_availability_returns_per_capability_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_shared_slack_availability(
        monkeypatch,
        available_capabilities={"message_send"},
    )
    tool = SimpleNamespace(
        name="slack_mixed",
        integration_dependencies=(
            ToolIntegrationDependency(provider_id="slack_agent", capability="message_send"),
            ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
            ToolIntegrationDependency(
                provider_id="slack_agent",
                capability="admin_runtime",
                visibility="runtime",
            ),
        ),
    )

    result = await get_tool_integration_availability(tool, tenant_id="tenant-a", include_runtime_only=False)

    assert result.tool_name == "slack_mixed"
    assert result.available is False
    assert [dependency.capability for dependency in result.dependencies] == ["message_send", "message_search"]
    search_dependency = result.dependencies[1]
    assert search_dependency.available is False
    assert search_dependency.source == "shared"
    assert search_dependency.missing_capabilities == ("message_search",)
    assert search_dependency.reason_code == "missing_scope"


async def test_tool_availability_snapshot_loads_external_status_once_per_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _install_status_service(
        monkeypatch,
        [
            _status_for("perplexity"),
            _status_for("newsapi", tenant_fields={"api_key"}),
        ],
    )
    tools = [
        SimpleNamespace(
            name="search_web",
            integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
        ),
        SimpleNamespace(
            name="get_url_context",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="perplexity", required=False, capability="web_search"),
            ),
        ),
        SimpleNamespace(
            name="company_news",
            integration_dependencies=(ToolIntegrationDependency(provider_id="newsapi", capability="company_news"),),
        ),
    ]

    snapshot = await build_tool_integration_availability_snapshot(
        tools,
        tenant_id="tenant-a",
        include_runtime_only=False,
    )

    assert snapshot.for_tool("search_web").available is False
    assert snapshot.for_tool("get_url_context").available is True
    company_news = snapshot.for_tool("company_news")
    assert company_news.available is True
    assert snapshot.for_tool("search_web").missing_required_provider_ids == ("perplexity",)
    assert snapshot.for_tool("get_url_context").missing_required_provider_ids == ()
    service.list_integration_status.assert_awaited_once_with("tenant-a")


async def test_tool_availability_snapshot_batches_managed_provider_once_per_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _slack_service, requested_capabilities = _install_shared_slack_availability(
        monkeypatch,
        available_capabilities={"message_send"},
    )
    tools = [
        SimpleNamespace(
            name="send_slack_message",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="message_send"),),
        ),
        SimpleNamespace(
            name="reply_to_slack_message",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="message_send"),),
        ),
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
            ),
        ),
    ]

    snapshot = await build_tool_integration_availability_snapshot(
        tools,
        tenant_id="tenant-a",
        include_runtime_only=False,
    )

    assert snapshot.for_tool("send_slack_message").available is True
    assert snapshot.for_tool("reply_to_slack_message").available is True
    assert snapshot.for_tool("search_slack_messages").available is False
    assert requested_capabilities == [INTEGRATION_SPECS["slack_agent"].capabilities]


async def test_tool_availability_snapshot_isolates_unavailable_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_shared_slack_availability(
        monkeypatch,
        available_capabilities={"message_send"},
    )
    tools = [
        SimpleNamespace(
            name="send_slack_message",
            integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="message_send"),),
        ),
        SimpleNamespace(
            name="search_slack_messages",
            integration_dependencies=(
                ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
            ),
        ),
    ]

    snapshot = await build_tool_integration_availability_snapshot(
        tools,
        tenant_id="tenant-a",
        include_runtime_only=False,
    )

    assert snapshot.for_tool("send_slack_message").available is True
    assert snapshot.for_tool("search_slack_messages").available is False


async def test_tool_availability_snapshot_cancels_shared_external_status_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    load_started = asyncio.Event()
    load_cancelled = asyncio.Event()

    async def list_integration_status(_tenant_id: str | None) -> list[IntegrationStatus]:
        load_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            load_cancelled.set()
            raise

    service = SimpleNamespace(list_integration_status=list_integration_status)
    monkeypatch.setattr(availability, "get_tenant_external_api_key_service", lambda: service)
    tool = SimpleNamespace(
        name="search_web",
        integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
    )

    snapshot_task = asyncio.create_task(
        build_tool_integration_availability_snapshot(
            [tool],
            tenant_id="tenant-a",
            include_runtime_only=False,
        )
    )
    await load_started.wait()
    snapshot_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await snapshot_task
    assert load_cancelled.is_set()


async def test_request_cached_availability_keeps_shared_load_for_sibling_waiter() -> None:
    load_started = asyncio.Event()
    release_load = asyncio.Event()
    load_cancelled = asyncio.Event()
    calls = 0
    available = IntegrationAvailability(
        integration_id="slack_agent",
        configured=True,
        source="shared",
        status="configured",
    )

    async def resolve_slack(_tenant_id: str | None) -> IntegrationAvailability:
        nonlocal calls
        calls += 1
        load_started.set()
        try:
            await release_load.wait()
        except asyncio.CancelledError:
            load_cancelled.set()
            raise
        return available

    register_integration_availability_resolver("slack_agent", resolve_slack)
    ensure_request_cache()
    first_waiter = asyncio.create_task(get_integration_availability("slack_agent", tenant_id="tenant-a"))
    sibling_waiter = asyncio.create_task(get_integration_availability("slack_agent", tenant_id="tenant-a"))
    await load_started.wait()
    await asyncio.sleep(0)

    first_waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first_waiter
    assert not load_cancelled.is_set()

    release_load.set()
    assert await sibling_waiter == available
    assert await get_integration_availability("slack_agent", tenant_id="tenant-a") == available
    assert calls == 1


async def test_agent_integration_dependencies_hide_unavailable_manifest_bound_agent() -> None:
    async def slack_unavailable(tenant_id: str | None) -> IntegrationAvailability:
        assert tenant_id == "tenant-a"
        return IntegrationAvailability(
            integration_id="slack_agent",
            configured=False,
            source="none",
            status="unconfigured",
            reason="Slack is not configured.",
        )

    register_integration_availability_resolver("slack_agent", slack_unavailable)

    assert get_required_integration_ids_for_agent("SlackAgent", parent_agent_name="MainAgent") == ("slack_agent",)
    assert (
        await agent_available_for_integrations("SlackAgent", parent_agent_name="MainAgent", tenant_id="tenant-a")
        is False
    )


async def test_agent_integration_dependencies_keep_unbound_agent() -> None:
    assert get_required_integration_ids_for_agent("ResearchAgent", parent_agent_name="MainAgent") == ()
    assert (
        await agent_available_for_integrations("ResearchAgent", parent_agent_name="MainAgent", tenant_id="tenant-a")
        is True
    )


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


@pytest.mark.parametrize(
    "configured,active,exists", [(True, True, True), (False, True, True), (True, False, True), (False, False, False)]
)
async def test_custom_api_tool_catalog_uses_tenant_availability(monkeypatch, configured, active, exists):
    integration_id = "3612cdfe-9e6c-4396-97ef-499012fc1974"
    service = SimpleNamespace(
        get_integration=AsyncMock(
            return_value=SimpleNamespace(configured=configured, is_active=active) if exists else None
        )
    )
    monkeypatch.setattr("framework.integrations.custom_api_service.get_custom_api_integration_service", lambda: service)
    tool = SimpleNamespace(name="call_api", integration_dependencies=[{"provider_id": integration_id}])
    result = await get_tool_integration_availability(tool, tenant_id="tenant-custom")
    assert result.dependencies[0].configured is (configured and active and exists)
    service.get_integration.assert_awaited_once_with("tenant-custom", integration_id)
    snapshot = await build_tool_integration_availability_snapshot([tool], tenant_id="tenant-custom")
    assert not snapshot.errors_by_tool_name
    assert not snapshot.errors_by_dependency


@pytest.mark.parametrize("required", [True, False])
async def test_requester_dependency_owner_is_authoritative_over_an_installed_bot(monkeypatch, required):
    """A native bot connection must never grant a user-owned tool's declared capability."""
    monkeypatch.setattr(availability, "AGENTFLOW_DECLARED_INTEGRATION_GATING_ENABLED", True)
    service, native_grants = _install_shared_slack_availability(monkeypatch, available_capabilities=set())
    service.get_app_settings.return_value = SimpleNamespace(
        client_id_configured=True,
        client_secret_configured=True,
        signing_secret_configured=True,
    )
    service.list_installations.return_value = [SimpleNamespace()]
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(provider="oidc", issuer="https://auth.example/a", subject="same-human", kind="human"),
        tenant_name="tenant-a",
    )
    old_principal = get_auth_principal()
    set_auth_principal(principal)

    async def integration_owner(tenant):
        assert tenant == "tenant-a"
        return IntegrationAvailability("slack_agent", True, "shared", "configured")

    async def dependency_owner(tenant, dependency, actor):
        assert tenant == "tenant-a"
        assert actor is principal
        return ToolIntegrationDependencyAvailability(
            provider_id=dependency.provider_id,
            required=dependency.required,
            capability=dependency.capability,
            visibility=dependency.visibility,
            configured=False,
            available=not dependency.required,
            source="shared",
            fields=(),
            missing_fields=(),
            missing_capabilities=(dependency.capability,) if dependency.required else (),
            reason_code="reconnect_required",
        )

    dependency = ToolIntegrationDependency(provider_id="slack_agent", capability="message_search", required=required)
    tool = SimpleNamespace(name="search_slack_messages", integration_dependencies=(dependency,))
    try:
        register_integration_availability_resolver(
            "slack_agent", integration_owner, dependency_resolver=dependency_owner
        )
        result = await get_tool_integration_availability(tool, tenant_id="tenant-a")
        assert result.dependencies[0].configured is False
        assert result.dependencies[0].available is (not required)
        assert result.dependencies[0].reason_code == "reconnect_required"
        assert await filter_required_integration_tools([tool], tenant_id="tenant-a") == ([] if required else [tool])
        service.get_app_settings.assert_not_awaited()
        service.list_installations.assert_not_awaited()
        assert native_grants == []
    finally:
        set_auth_principal(old_principal)


async def test_integration_request_cache_distinguishes_canonical_requester_namespaces():
    """The same human subject from another trusted issuer cannot inherit the previous connection grant."""
    old_principal = get_auth_principal()
    calls = []

    async def integration_owner(tenant):
        actor = get_auth_principal()
        calls.append((tenant, actor.user_id))
        return IntegrationAvailability("slack_agent", actor.identity.issuer.endswith("/a"), "shared", "configured")

    register_integration_availability_resolver("slack_agent", integration_owner)
    try:
        for issuer, configured in [("https://auth.example/a", True), ("https://auth.example/b", False)]:
            principal = AuthenticatedPrincipal(
                identity=PrincipalRef(provider="oidc", issuer=issuer, subject="same-human", kind="human"),
                tenant_name="tenant-a",
            )
            set_auth_principal(principal)
            first = await get_integration_availability("slack_agent", tenant_id="tenant-a")
            assert first.configured is configured
            assert await get_integration_availability("slack_agent", tenant_id="tenant-a") is first
        assert len(calls) == 2
        assert calls[0][0] == calls[1][0] == "tenant-a"
        assert calls[0][1] != calls[1][1]
    finally:
        set_auth_principal(old_principal)

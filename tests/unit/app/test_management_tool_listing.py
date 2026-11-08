from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import NAMESPACE_DNS, uuid4, uuid5

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from app.endpoints import management
from app.endpoints.shared import ToolDryRunRequest
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.models.enums import ExecutionType
from framework.services.agent_tool_requirements import RequiredToolError
from framework.services.resource_dependencies import resource_dependencies
from framework.services.tool_service import (
    TOOL_INACTIVE_REASON_DELETED,
    TOOL_INACTIVE_REASON_GLOBAL_DISABLED,
    TOOL_INACTIVE_REASON_KEY,
    ToolCatalogRow,
    ToolData,
    ToolService,
)
from framework.tools import tool as tool_module
from framework.tools.integration_dependencies import (
    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    ToolIntegrationAvailability,
    ToolIntegrationDependency,
    ToolIntegrationDependencyAvailability,
)
from framework.tools.sandbox.deno_argv import deno_executable_ready

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _code_dependency_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """These handlers run against stub databases, so the skill-row edges are the code graph alone."""

    async def _read_skill_dependency_graph():
        return resource_dependencies()

    monkeypatch.setattr(management, "_read_skill_dependency_graph", _read_skill_dependency_graph)

    async def _read_session_skill_dependency_graph(_session):
        return resource_dependencies()

    monkeypatch.setattr(management, "read_skill_dependency_graph", _read_session_skill_dependency_graph)


@pytest.fixture(scope="module", autouse=True)
def load_app_before_registry_mocks():
    # The shared teardown cleans main.agent_registry. Load it before any test
    # substitutes registry entries, so standalone runs cannot discover tools
    # for the first time while those substitutes are installed.
    import main  # noqa: F401


@pytest.mark.parametrize("status", ["unavailable", "needs_review"])
def test_removed_mcp_assignment_cannot_reappear_from_warm_registry(monkeypatch, status):
    persisted = ToolData(
        id=str(uuid4()),
        name="mcp_qa_lookup",
        description="Lookup",
        function_code=None,
        source="mcp_server",
        configuration={
            "mcp": {
                "server_id": str(uuid4()),
                "remote_tool_name": "lookup",
                "input_schema": {"type": "object", "properties": {}},
                "tool_digest": "a" * 64,
                "credential_scope_policy": "tenant_required",
                "catalog_status": status,
            }
        },
    )
    registry_read = Mock(return_value=_runtime_tool(persisted.name))
    monkeypatch.setattr(management.tool_registry, "get_tool", registry_read)
    assignment = management.ToolAssignmentState(
        enabled=True, config={}, assignment_enabled=True, persisted_tool=persisted
    )
    assert management._runtime_tools_for_unloaded_assignments({persisted.name: assignment}) == []
    registry_read.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("assign_to_agent", [True, False])
async def test_tool_creation_can_leave_catalog_tool_unassigned(monkeypatch, assign_to_agent):
    db = SimpleNamespace(assign_tool_to_agent=AsyncMock())
    agent = SimpleNamespace(tool_manager=SimpleNamespace(replace_tool=Mock()))
    tool = SimpleNamespace(id="tool-new", name="new_tool")
    row = SimpleNamespace(id=tool.id)
    info = SimpleNamespace(model_dump=lambda **_: {"id": tool.id})
    build_info = AsyncMock(return_value=info)
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", AsyncMock())
    monkeypatch.setattr(management, "_resolve_persisted_agent_db_id", AsyncMock(return_value="agent-main"))
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(management, "_resolve_tool_registration_runtime", lambda _: {"sandbox_mode": "deno"})
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    create = AsyncMock(return_value=row)
    monkeypatch.setattr(ToolService, "create_tool", create)
    monkeypatch.setattr(management, "tool_runtime_from_data", lambda _: tool)
    monkeypatch.setattr(management, "_invalidate_runtime_caches", AsyncMock())
    monkeypatch.setattr(management, "_build_tool_info", build_info)

    result = await management.register_tool(
        management.ToolRegistrationRequest(
            name=tool.name,
            description="New tool",
            function_code="export function new_tool() { return {}; }",
            assign_to_agent=assign_to_agent,
        ),
        id="MainAgent",
        current_user=SimpleNamespace(user_id="user-1", principal_type="user", token_scopes=[]),
    )

    create.assert_awaited_once()
    assert result["tool_id"] == tool.id
    assert result["persisted"] is True
    if assign_to_agent:
        db.assign_tool_to_agent.assert_awaited_once_with("agent-main", tool.id)
        agent.tool_manager.replace_tool.assert_called_once_with(tool)
    else:
        db.assign_tool_to_agent.assert_not_awaited()
        agent.tool_manager.replace_tool.assert_not_called()
        assert build_info.call_args.args[1:] == (None, None)
        assert build_info.call_args.kwargs["assigned_agents"] == []


def test_tool_creation_assignment_option_requires_a_boolean():
    with pytest.raises(ValidationError):
        management.ToolRegistrationRequest(
            name="new_tool",
            description="New tool",
            function_code="export function new_tool() {}",
            assign_to_agent="false",
        )


requires_deno = pytest.mark.skipif(not deno_executable_ready(), reason="Deno executable is not installed")


@requires_deno
def test_javascript_tool_registration_derives_schema_from_jsdoc() -> None:
    request = management.ToolRegistrationRequest(
        name="lookup_account",
        description="Return account details",
        function_code=(
            "/** @param account_name - Account name. */\n"
            "export function lookup_account(account_name) { return { account_name }; }"
        ),
        secure_execution=True,
    )

    assert management._resolve_tool_registration_runtime(request)["args_schema"] == {
        "type": "object",
        "properties": {"account_name": {"type": "string", "description": "Account name."}},
        "required": ["account_name"],
    }


def test_tool_registration_rejects_python_source() -> None:
    with pytest.raises(HTTPException, match="JavaScript/TypeScript"):
        management._resolve_tool_registration_runtime(
            management.ToolRegistrationRequest(
                name="lookup_account",
                description="Return account details",
                function_code="def lookup_account() -> dict:\n    return {}",
            )
        )


@pytest.mark.asyncio
async def test_register_tool_reraises_non_unique_integrity_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_resolve_persisted_agent_db_id(_agent_ref: str) -> str:
        return "agent-db-id"

    async def fake_create_tool(**_kwargs):
        raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23503"))

    async def fake_get_tool_by_name(_name: str, *, include_inactive: bool = False):
        return None

    class FakeToolManager:
        def get_tool_by_id(self, _tool_id: str):
            return None

        def get_tool(self, _tool_name: str):
            return None

    fake_agent = SimpleNamespace(name="MainAgent", tool_manager=FakeToolManager())

    async def fake_get_agent_by_id(_agent_id: str):
        return fake_agent

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "_resolve_persisted_agent_db_id", fake_resolve_persisted_agent_db_id)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(ToolService, "create_tool", fake_create_tool)
    monkeypatch.setattr(
        management,
        "_resolve_tool_registration_runtime",
        lambda _request: {"sandbox_mode": "deno", "export_name": "custom_tool", "param_names": []},
    )

    with pytest.raises(IntegrityError):
        await management.register_tool(
            management.ToolRegistrationRequest(
                name="custom_tool",
                description="Custom tool",
                function_code="export function custom_tool() { return { ok: true }; }",
                export_name="custom_tool",
                sandbox_mode="deno",
                secure_execution=True,
            ),
            id="MainAgent",
            current_user=SimpleNamespace(
                user_id="auth0|user",
                principal_type="user",
                token_scopes=[],
            ),
        )


def test_assignment_approval_config_rejects_timeout_outside_contract() -> None:
    for timeout in (1, 300.5):
        with pytest.raises(HTTPException) as exc_info:
            management._validate_assignment_approval_config(
                {"require_approval": True, "approval_timeout": timeout},
                tool_name="dangerous_tool",
            )

        assert exc_info.value.status_code == 500
        assert (
            exc_info.value.detail
            == "agent_tools.config.approval_timeout for tool 'dangerous_tool' must be an integer between 30 and 86400"
        )


def test_assignment_approval_config_defaults_to_no_timeout() -> None:
    approval_config = management._validate_assignment_approval_config(
        {"require_approval": True},
        tool_name="dangerous_tool",
    )

    assert approval_config is not None
    assert approval_config.timeout_seconds is None


def _runtime_tool(name: str, **overrides: Any) -> SimpleNamespace:
    data: dict[str, Any] = {
        "id": name,
        "name": name,
        "label": None,
        "description": f"{name} tool.",
        "input_schema_openai": {"type": "object", "properties": {}},
        "group": None,
        "icon": None,
        "icon_variant": None,
        "icon_color": None,
        "animation_type": None,
        "timeline_source": None,
        "source": "system",
        "show_in_timeline": True,
        "show_in_panel": False,
        "client_dependencies": [],
        "version": 1,
        "updated_at": None,
        "auth": None,
        "supports_async": True,
        "credentials": None,
        "role": ExecutionType.TOOL,
        "required_artifacts": frozenset(),
        "required_skills": frozenset(),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


class _NoToolAssignmentSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, *_args, **_kwargs):
        return SimpleNamespace(fetchall=lambda: [])


class _NoToolAssignmentDB:
    @staticmethod
    def async_session_factory():
        return _NoToolAssignmentSession()


async def _empty_agent_tool_assignment_db():
    return _NoToolAssignmentDB()


def _user_principal(*, user_id: str = "auth0|admin-user") -> SimpleNamespace:
    return SimpleNamespace(
        user_id=user_id,
        principal_type="user",
        token_scopes=["openid", "profile"],
    )


def _machine_principal(*, token_scopes: list[str]) -> SimpleNamespace:
    return SimpleNamespace(
        user_id="machine-client",
        principal_type="machine",
        token_scopes=token_scopes,
    )


def _assignment_row(
    name: str,
    *,
    tool_id: str | None = None,
    agent_id: str = "agent-main",
    is_active: bool = True,
    tool_is_active: bool = True,
    config: dict[str, Any] | None = None,
    source: str = "system",
    agent_is_system_agent: bool = True,
    function_code: str = "",
    metadata: dict[str, Any] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        tool_name=name,
        agent_id=agent_id,
        is_active=is_active,
        tool_is_active=tool_is_active,
        config=config or {},
        tool_id=tool_id or f"{name}-id",
        persisted_tool_name=name,
        description=f"{name} tool.",
        function_code=function_code,
        configuration={},
        created_by_user_id=None,
        source=source,
        created_at=None,
        updated_at=None,
        metadata=metadata or {},
        agent_is_system_agent=agent_is_system_agent,
    )


def test_management_router_exposes_global_catalog_approval_route() -> None:
    matching_routes = [
        route
        for route in management.router.routes
        if getattr(route, "path", None) == "/agent/tools/catalog/{tool_identifier}/approval"
    ]

    assert len(matching_routes) == 1
    assert getattr(matching_routes[0], "methods", set()) == {"PUT"}


def test_tool_approval_update_rejects_coerced_values() -> None:
    with pytest.raises(ValidationError):
        management.ToolApprovalUpdate(enabled="true", timeout_seconds=120)

    for invalid_timeout in ("120", True, 10):
        with pytest.raises(ValidationError):
            management.ToolApprovalUpdate(enabled=True, timeout_seconds=invalid_timeout)

        with pytest.raises(ValidationError):
            management.ToolAssignmentConfigUpdate(approval_timeout=invalid_timeout)


def test_tool_info_runtime_visibility_schema_is_exact() -> None:
    field_schema = management.ToolInfo.model_json_schema()["properties"]["runtime_visibility"]

    assert field_schema["default"] == "always"
    assert field_schema["enum"] == ["always", "goal_mode", "direct_only"]


@pytest.mark.asyncio
async def test_build_tool_info_preserves_goal_mode_runtime_visibility() -> None:
    runtime_tool = _runtime_tool("checkpoint_goal", runtime_visibility="goal_mode")

    result = await management._build_tool_info(
        runtime_tool, SimpleNamespace(name="MainAgent"), agent_id="agent-main", resource_graph={}
    )

    assert result.runtime_visibility == "goal_mode"


@pytest.mark.asyncio
async def test_build_tool_info_includes_catalog_visible_integration_dependencies() -> None:
    runtime_tool = _runtime_tool(
        "dependency_tool",
        integration_dependencies=(
            ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
            ToolIntegrationDependency(
                provider_id="reddit",
                capability="social_discussions",
                visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
            ),
        ),
    )

    class FakeToolManager:
        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

    agent = SimpleNamespace(
        name="MainAgent",
        tool_manager=FakeToolManager(),
    )

    result = await management._build_tool_info(runtime_tool, agent, agent_id="agent-main", resource_graph={})

    assert result.integration_dependencies == [
        {
            "provider_id": "perplexity",
            "required": True,
            "visibility": "catalog",
            "capability": "web_search",
        }
    ]


@pytest.mark.asyncio
async def test_build_tool_info_includes_catalog_visible_integration_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_tool = _runtime_tool(
        "slack_search",
        integration_dependencies=(
            ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),
            ToolIntegrationDependency(
                provider_id="slack_agent",
                capability="admin_runtime",
                visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
            ),
        ),
    )

    async def fake_get_tool_integration_availability(tool, *, tenant_id=None, include_runtime_only=True):
        assert tool is runtime_tool
        assert tenant_id is None
        assert include_runtime_only is False
        return ToolIntegrationAvailability(
            tool_name=tool.name,
            dependencies=(
                ToolIntegrationDependencyAvailability(
                    provider_id="slack_agent",
                    required=True,
                    capability="message_search",
                    visibility="catalog",
                    configured=False,
                    available=False,
                    source="shared",
                    missing_fields=(),
                    missing_capabilities=("message_search",),
                    fields=(),
                    reason_code="missing_scope",
                    reason="Slack capability 'message_search' is unavailable through syncly: missing_scope.",
                ),
            ),
        )

    monkeypatch.setattr(management, "get_tool_integration_availability", fake_get_tool_integration_availability)

    result = await management._build_tool_info(
        runtime_tool, SimpleNamespace(name="MainAgent"), agent_id="agent-main", resource_graph={}
    )

    assert result.integration_availability is not None
    assert result.integration_availability.available is False
    assert result.integration_availability.missing_required_provider_ids == ["slack_agent"]
    [dependency] = result.integration_availability.dependencies
    assert dependency.provider_id == "slack_agent"
    assert dependency.capability == "message_search"
    assert dependency.source == "shared"
    assert dependency.missing_capabilities == ["message_search"]
    assert dependency.reason_code == "missing_scope"


@pytest.mark.asyncio
async def test_build_tool_info_uses_prefetched_integration_availability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_tool = _runtime_tool(
        "search_web",
        integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
    )
    prefetched = ToolIntegrationAvailability(
        tool_name="search_web",
        dependencies=(
            ToolIntegrationDependencyAvailability(
                provider_id="perplexity",
                required=True,
                capability="web_search",
                visibility="catalog",
                configured=True,
                available=True,
                source="tenant",
                missing_fields=(),
                fields=(),
            ),
        ),
    ).to_dict()

    async def fail_individual_lookup(_tool):
        raise AssertionError("prefetched list responses must not resolve availability per tool")

    monkeypatch.setattr(management, "_tool_integration_availability_for_response", fail_individual_lookup)

    result = await management._build_tool_info(
        runtime_tool,
        SimpleNamespace(name="MainAgent"),
        agent_id="agent-main",
        integration_availability_by_tool_name={"search_web": prefetched},
        resource_graph={},
    )

    assert result.integration_availability is not None
    assert result.integration_availability.available is True
    assert result.integration_availability.dependencies[0].provider_id == "perplexity"


@pytest.mark.asyncio
async def test_tool_integration_availability_map_keeps_unrelated_tool_metadata_on_lookup_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    available_tool = _runtime_tool(
        "search_web",
        integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
    )
    failed_tool = _runtime_tool(
        "search_slack_messages",
        integration_dependencies=(ToolIntegrationDependency(provider_id="slack_agent", capability="message_search"),),
    )
    available = ToolIntegrationAvailability(
        tool_name="search_web",
        dependencies=(
            ToolIntegrationDependencyAvailability(
                provider_id="perplexity",
                required=True,
                capability="web_search",
                visibility="catalog",
                configured=True,
                available=True,
                source="platform",
                missing_fields=(),
                fields=(),
            ),
        ),
    )

    class FakeSnapshot:
        @staticmethod
        def for_tool(tool_name: str):
            if tool_name == "search_slack_messages":
                raise RuntimeError("shared availability unavailable")
            return available

    async def fake_snapshot_builder(tools, *, tenant_id=None, include_runtime_only=True):
        assert list(tools) == [available_tool, failed_tool]
        assert tenant_id is None
        assert include_runtime_only is False
        return FakeSnapshot()

    monkeypatch.setattr(management, "build_tool_integration_availability_snapshot", fake_snapshot_builder)

    result = await management._tool_integration_availability_map_for_response([available_tool, failed_tool])

    assert result["search_web"] == available.to_dict()
    assert result["search_slack_messages"] is None


@pytest.mark.asyncio
async def test_get_agent_tool_assignments_keeps_user_agent_system_tool_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executed_sql: list[str] = []

    class FakeRows:
        def fetchall(self):
            return [
                _assignment_row(
                    "parent_tool",
                    tool_id="parent-tool-id",
                    agent_id="user-sub-agent",
                    is_active=False,
                    agent_is_system_agent=False,
                )
            ]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, statement, *_args, **_kwargs):
            executed_sql.append(str(statement))
            return FakeRows()

    class FakeDB:
        def async_session_factory(self):
            return FakeSession()

    async def fake_get_database():
        return FakeDB()

    monkeypatch.setattr(management, "get_database", fake_get_database)
    result = await management._get_agent_tool_assignments("user-sub-agent")

    assert result["parent_tool"].enabled is False
    assert result["parent_tool"].tool_id == "parent-tool-id"
    assert result["parent_tool"].persisted_tool is not None
    assert len(executed_sql) == 1
    assert "t.extra_metadata AS metadata" in executed_sql[0]
    assert "t.metadata" not in executed_sql[0]


@pytest.mark.asyncio
async def test_get_agent_tool_assignments_skips_deleted_persisted_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRows:
        def fetchall(self):
            return [
                _assignment_row(
                    "deleted_tool",
                    tool_id="deleted-tool-id",
                    is_active=False,
                    tool_is_active=False,
                    metadata={TOOL_INACTIVE_REASON_KEY: TOOL_INACTIVE_REASON_DELETED},
                ),
                _assignment_row(
                    "disabled_tool",
                    tool_id="disabled-tool-id",
                    is_active=False,
                    tool_is_active=False,
                    metadata={TOOL_INACTIVE_REASON_KEY: TOOL_INACTIVE_REASON_GLOBAL_DISABLED},
                ),
            ]

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def execute(self, *_args, **_kwargs):
            return FakeRows()

    class FakeDB:
        def async_session_factory(self):
            return FakeSession()

    async def fake_get_database():
        return FakeDB()

    monkeypatch.setattr(management, "get_database", fake_get_database)
    result = await management._get_agent_tool_assignments("agent-main")

    assert "deleted_tool" not in result
    assert result["disabled_tool"].tool_id == "disabled-tool-id"


@pytest.mark.asyncio
async def test_ensure_tool_catalog_for_settings_uses_cached_tenant_convergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = object()
    calls: list[tuple[object, bool]] = []

    async def fake_get_database():
        return database

    class FakeToolRegistry:
        @staticmethod
        async def ensure_system_tools_synced_to_db(db, *, raise_on_error: bool = True):
            calls.append((db, raise_on_error))
            return 0

    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())

    await management._ensure_tool_catalog_for_settings()

    assert calls == [(database, False)]


@pytest.mark.asyncio
async def test_list_global_tools_uses_catalog_rows_independent_of_agent_assignments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system_tool = _runtime_tool(
        "search_web",
        id="system-runtime-id",
        description="Search the web.",
        group="Web",
        integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
    )
    user_tool = _runtime_tool(
        "customer_echo",
        id="user-runtime-id",
        description="Echo customer data.",
        group="Custom",
        function_code="def customer_echo(value: str): return value",
    )
    disabled_user_tool = _runtime_tool(
        "disabled_customer_echo",
        id="disabled-user-runtime-id",
        description="Echo disabled customer data.",
        group="Custom",
        function_code="def disabled_customer_echo(value: str): return value",
    )
    mcp_tool = _runtime_tool(
        "mcp_retail_demo_return_policy",
        id="mcp-runtime-id",
        description="Return policy.",
        group="MCP",
    )
    persisted_rows = [
        ToolData(
            id="system-tool-id",
            name="search_web",
            description="Search the web.",
            function_code="",
            source="system",
            is_active=False,
        ),
        ToolData(
            id="user-tool-id",
            name="customer_echo",
            description="Echo customer data.",
            function_code="def customer_echo(value: str): return value",
            source="custom",
            is_active=True,
        ),
        ToolData(
            id="disabled-user-tool-id",
            name="disabled_customer_echo",
            description="Echo disabled customer data.",
            function_code="def disabled_customer_echo(value: str): return value",
            source="custom",
            is_active=False,
            metadata={TOOL_INACTIVE_REASON_KEY: TOOL_INACTIVE_REASON_GLOBAL_DISABLED},
        ),
        ToolData(
            id="mcp-tool-id",
            name="mcp_retail_demo_return_policy",
            description="Return policy.",
            function_code=None,
            source="mcp_server",
            is_active=False,
            metadata={TOOL_INACTIVE_REASON_KEY: TOOL_INACTIVE_REASON_GLOBAL_DISABLED},
        ),
        ToolData(
            id="deleted-user-tool-id",
            name="deleted_customer_echo",
            description="Deleted customer data.",
            function_code="def deleted_customer_echo(value: str): return value",
            source="custom",
            is_active=False,
            metadata={TOOL_INACTIVE_REASON_KEY: TOOL_INACTIVE_REASON_DELETED},
        ),
        ToolData(
            id="legacy-inactive-user-tool-id",
            name="legacy_inactive_customer_echo",
            description="Legacy inactive customer data.",
            function_code="def legacy_inactive_customer_echo(value: str): return value",
            source="custom",
            is_active=False,
        ),
    ]
    list_calls: list[dict[str, Any]] = []

    async def fake_require_admin(_current_user):
        return None

    async def fake_ensure_catalog():
        return None

    async def fake_list_tools(**kwargs):
        list_calls.append(kwargs)
        return persisted_rows

    async def fake_active_agents_by_tool_id(*, tool_ids=None, session=None):
        return {}

    availability_batches: list[list[str]] = []

    async def fake_availability_map(tools):
        availability_batches.append([tool.name for tool in tools])
        return {
            "search_web": ToolIntegrationAvailability(
                tool_name="search_web",
                dependencies=(
                    ToolIntegrationDependencyAvailability(
                        provider_id="perplexity",
                        required=True,
                        capability="web_search",
                        visibility="catalog",
                        configured=False,
                        available=False,
                        source="none",
                        missing_fields=(),
                        fields=(),
                        missing_capabilities=("web_search",),
                        reason="Perplexity integration is not configured.",
                    ),
                ),
            ).to_dict()
        }

    def fake_runtime_tool(persisted):
        return {
            "search_web": system_tool,
            "customer_echo": user_tool,
            "disabled_customer_echo": disabled_user_tool,
            "mcp_retail_demo_return_policy": mcp_tool,
        }[persisted.name]

    monkeypatch.setattr(management, "get_database", _empty_agent_tool_assignment_db)
    monkeypatch.setattr(management, "_mcp_server_name_map", AsyncMock(return_value={}))
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", fake_ensure_catalog)
    monkeypatch.setattr(ToolService, "list_tools", fake_list_tools)
    monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", fake_runtime_tool)
    monkeypatch.setattr(management, "_active_agents_by_tool_id", fake_active_agents_by_tool_id)
    monkeypatch.setattr(management, "_tool_integration_availability_map_for_response", fake_availability_map)

    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy(
            "test.catalog",
            hidden_tools={"mcp_retail_demo_return_policy"},
        )
        result = await management.list_global_tools(include_disabled=True, current_user=SimpleNamespace())
    finally:
        extension_contribution_registry.restore(snapshot)

    assert len(list_calls) == 1
    assert list_calls[0]["include_system"] is True
    assert list_calls[0]["include_inactive"] is True
    assert list_calls[0]["catalog_only"] is True
    by_name = {tool.name: tool for tool in result}
    assert by_name["search_web"].id == "system-tool-id"
    assert by_name["search_web"].enabled is False
    assert by_name["search_web"].source == "system"
    assert by_name["search_web"].agents == []
    assert by_name["search_web"].integration_availability is not None
    assert by_name["search_web"].integration_availability.available is False
    assert by_name["customer_echo"].id == "user-tool-id"
    assert by_name["customer_echo"].enabled is True
    assert by_name["customer_echo"].source == "custom"
    assert by_name["disabled_customer_echo"].id == "disabled-user-tool-id"
    assert by_name["disabled_customer_echo"].enabled is False
    assert "mcp_retail_demo_return_policy" not in by_name
    assert "deleted_customer_echo" not in by_name
    assert "legacy_inactive_customer_echo" not in by_name
    assert availability_batches == [["search_web", "customer_echo", "disabled_customer_echo"]]


@pytest.mark.asyncio
async def test_resolve_global_tool_for_enablement_rejects_deleted_user_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted = ToolData(
        id="deleted-user-tool-id",
        name="deleted_customer_echo",
        description="Deleted customer data.",
        function_code="def deleted_customer_echo(value: str): return value",
        source="custom",
        is_active=False,
        metadata={TOOL_INACTIVE_REASON_KEY: TOOL_INACTIVE_REASON_DELETED},
    )

    async def fake_get_tool(_tool_id: str):
        return persisted

    def fail_runtime_lookup(_persisted):
        raise AssertionError("deleted user tools must be rejected before runtime loading")

    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", fail_runtime_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await management._resolve_global_tool_for_enablement("deleted-user-tool-id")

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Tool 'deleted-user-tool-id' not found in the global tool catalog"


@pytest.mark.asyncio
async def test_update_global_tool_enabled_updates_catalog_and_invalidates_agent_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_tool = _runtime_tool("search_web", id="system-runtime-id", description="Search the web.")
    persisted = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=True,
    )
    updated = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=False,
    )
    set_active_calls: list[tuple[str, bool]] = []
    tenant_state_invalidated = False
    cache_invalidated = False

    async def fake_require_admin(_current_user):
        return None

    async def fake_ensure_catalog():
        return None

    async def fake_resolve_global_tool(_tool_identifier: str):
        return persisted, runtime_tool

    async def fake_set_tool_active(tool_id: str, enabled: bool):
        set_active_calls.append((tool_id, enabled))
        return updated

    class FakeToolRegistry:
        @staticmethod
        def invalidate_tenant_state():
            nonlocal tenant_state_invalidated
            tenant_state_invalidated = True

    class FakeAgentRegistry:
        @staticmethod
        async def invalidate_cache(agent_id=None, global_invalidation: bool = False):
            nonlocal cache_invalidated
            assert agent_id is None
            assert global_invalidation is False
            cache_invalidated = True

    agents_lookup_calls: list[str | None] = []

    async def fake_active_agents_by_tool_id(tool_id: str | None = None):
        agents_lookup_calls.append(tool_id)
        return {"system-tool-id": [management.ToolAgentInfo(id="agent-1", name="MainAgent")]}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", fake_ensure_catalog)
    monkeypatch.setattr(management, "_resolve_global_tool_for_enablement", fake_resolve_global_tool)
    monkeypatch.setattr(ToolService, "set_tool_active", fake_set_tool_active)
    monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", lambda _persisted: runtime_tool)
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeAgentRegistry())
    monkeypatch.setattr(management, "_active_agents_by_tool_id", fake_active_agents_by_tool_id)

    result = await management.update_global_tool_enabled(
        management.ToolAvailabilityUpdate(enabled=False),
        tool_identifier="system-tool-id",
        current_user=_user_principal(),
    )

    assert set_active_calls == [("system-tool-id", False)]
    assert tenant_state_invalidated is True
    assert cache_invalidated is True
    assert result.id == "system-tool-id"
    assert result.name == "search_web"
    assert result.enabled is False
    # The SPA merges this response into its catalog row, so ``agents`` must be
    # the real active assignments, not an empty placeholder.
    assert agents_lookup_calls == ["system-tool-id"]
    assert [(agent.id, agent.name) for agent in result.agents] == [("agent-1", "MainAgent")]


@pytest.mark.asyncio
async def test_update_global_tool_enabled_ignores_post_commit_cache_invalidation_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_tool = _runtime_tool("search_web", id="system-runtime-id", description="Search the web.")
    persisted = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=True,
    )
    updated = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=False,
    )

    async def fake_require_admin(_current_user):
        return None

    async def fake_ensure_catalog():
        return None

    async def fake_resolve_global_tool(_tool_identifier: str):
        return persisted, runtime_tool

    async def fake_set_tool_active(_tool_id: str, _enabled: bool):
        return updated

    class FakeToolRegistry:
        @staticmethod
        def invalidate_tenant_state():
            raise RuntimeError("tenant state invalidation failed")

    def unavailable_agent_registry():
        raise RuntimeError("agent registry unavailable")

    async def fake_active_agents_by_tool_id(tool_id: str | None = None):
        assert tool_id == "system-tool-id"
        return {}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", fake_ensure_catalog)
    monkeypatch.setattr(management, "_resolve_global_tool_for_enablement", fake_resolve_global_tool)
    monkeypatch.setattr(ToolService, "set_tool_active", fake_set_tool_active)
    monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", lambda _persisted: runtime_tool)
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())
    monkeypatch.setattr(management, "get_agent_registry", unavailable_agent_registry)
    monkeypatch.setattr(management, "_active_agents_by_tool_id", fake_active_agents_by_tool_id)

    result = await management.update_global_tool_enabled(
        management.ToolAvailabilityUpdate(enabled=False),
        tool_identifier="system-tool-id",
        current_user=_user_principal(),
    )

    assert result.id == "system-tool-id"
    assert result.enabled is False
    assert result.agents == []


@pytest.mark.asyncio
async def test_update_global_tool_enabled_rejects_admin_machine_without_tool_write_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_ensure_catalog():
        raise AssertionError("machine tokens without tools:write must fail before catalog mutation work")

    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", fail_ensure_catalog)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_global_tool_enabled(
            management.ToolAvailabilityUpdate(enabled=False),
            tool_identifier="system-tool-id",
            current_user=_machine_principal(token_scopes=["agentflow:admin"]),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Missing required tool scope: tools:write"


@pytest.mark.asyncio
async def test_update_global_tool_approval_updates_catalog_and_invalidates_agent_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_tool = _runtime_tool("search_web", id="system-runtime-id", description="Search the web.")
    persisted = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=True,
        configuration={"require_approval": False, "approval_timeout": 300},
    )
    updated = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=True,
        configuration={"require_approval": True, "approval_timeout": 120},
    )
    approval_calls: list[tuple[str, bool, int]] = []
    tenant_state_invalidated = False
    cache_invalidated = False

    async def fake_require_admin(_current_user):
        return None

    async def fake_ensure_catalog():
        return None

    async def fake_resolve_global_tool(_tool_identifier: str):
        return persisted, runtime_tool

    async def fake_set_tool_approval_config(tool_id: str, *, require_approval: bool, approval_timeout: int):
        approval_calls.append((tool_id, require_approval, approval_timeout))
        return updated

    async def fail_get_agent_by_id(_agent_id: str):
        raise AssertionError("global catalog approval updates must not require an agent assignment")

    class FakeToolRegistry:
        @staticmethod
        def invalidate_tenant_state():
            nonlocal tenant_state_invalidated
            tenant_state_invalidated = True

    class FakeAgentRegistry:
        @staticmethod
        async def invalidate_cache(agent_id=None, global_invalidation: bool = False):
            nonlocal cache_invalidated
            assert agent_id is None
            assert global_invalidation is False
            cache_invalidated = True

    agents_lookup_calls: list[str | None] = []

    async def fake_active_agents_by_tool_id(tool_id: str | None = None):
        agents_lookup_calls.append(tool_id)
        return {"system-tool-id": [management.ToolAgentInfo(id="agent-1", name="MainAgent")]}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", fake_ensure_catalog)
    monkeypatch.setattr(management, "_resolve_global_tool_for_enablement", fake_resolve_global_tool)
    monkeypatch.setattr(ToolService, "set_tool_approval_config", fake_set_tool_approval_config)
    monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", lambda _persisted: runtime_tool)
    monkeypatch.setattr(management, "get_agent_by_id", fail_get_agent_by_id)
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeAgentRegistry())
    monkeypatch.setattr(management, "_active_agents_by_tool_id", fake_active_agents_by_tool_id)

    result = await management.update_global_tool_approval(
        management.ToolApprovalUpdate(enabled=True, timeout_seconds=120),
        tool_identifier="system-tool-id",
        current_user=_user_principal(),
    )

    assert approval_calls == [("system-tool-id", True, 120)]
    assert tenant_state_invalidated is True
    assert cache_invalidated is True
    assert result.id == "system-tool-id"
    assert result.name == "search_web"
    assert result.requires_approval is True
    # The SPA merges this response into its catalog row, so ``agents`` must be
    # the real active assignments, not an empty placeholder.
    assert agents_lookup_calls == ["system-tool-id"]
    assert [(agent.id, agent.name) for agent in result.agents] == [("agent-1", "MainAgent")]


@pytest.mark.asyncio
async def test_update_global_tool_approval_rejects_admin_machine_without_approval_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_ensure_catalog():
        raise AssertionError("machine tokens without tools:approve-config must fail before catalog mutation work")

    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", fail_ensure_catalog)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_global_tool_approval(
            management.ToolApprovalUpdate(enabled=True, timeout_seconds=120),
            tool_identifier="system-tool-id",
            current_user=_machine_principal(token_scopes=["agentflow:admin", "tools:write"]),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Missing required tool scope: tools:approve-config"


@pytest.mark.asyncio
async def test_build_tool_info_assignment_approval_overrides_catalog_default() -> None:
    runtime_tool = _runtime_tool("search_web", id="runtime-search-web", description="Search the web.")
    persisted = ToolData(
        id="system-tool-id",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        configuration={"require_approval": True, "approval_timeout": 120},
    )

    result = await management._build_tool_info(
        runtime_tool,
        None,
        "agent-main",
        assignment_config={"require_approval": False},
        persisted_tool=persisted,
        resource_graph={},
    )

    assert result.requires_approval is False


@pytest.mark.asyncio
async def test_resolve_tool_for_enablement_reads_inactive_persisted_tools_by_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted = ToolData(
        id="tool-archived",
        name="archived_tool",
        description="Archived tool.",
        function_code="def archived_tool():\n    return None",
        source="custom",
        is_active=False,
    )
    id_lookups: list[str] = []
    runtime_tool = _runtime_tool("archived_tool", id="tool-archived")

    class FakeToolManager:
        @staticmethod
        def get_tool_by_id(_tool_id: str):
            return None

        @staticmethod
        def get_tool(_name: str):
            return None

    class FakeAgent:
        tool_manager = FakeToolManager()

    async def fake_get_tool(tool_id: str):
        id_lookups.append(tool_id)
        return persisted

    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(management, "_runtime_tool_from_catalog_row", lambda _persisted: runtime_tool)

    result, result_persisted = await management._resolve_tool_for_enablement(FakeAgent(), "tool-archived")

    assert result.name == "archived_tool"
    assert result_persisted is persisted
    assert id_lookups == ["tool-archived"]


@pytest.mark.asyncio
async def test_update_tool_enabled_allows_existing_system_tool_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    system_tool = _runtime_tool(
        "planning",
        description="Plan work.",
        group="Capability",
    )

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return system_tool

        @staticmethod
        def remove_tool(_name: str):
            raise AssertionError("enabling should not remove the tool")

        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

    class FakeAgent:
        name = "MainAgent"
        tool_manager = FakeToolManager()

        @staticmethod
        def register_tool(_tool):
            return None

    class FakeDB:
        def __init__(self) -> None:
            self.assigned: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assigned.append((agent_id, tool_name))
            return True

    fake_db = FakeDB()

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return fake_db

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return system_tool, None

    async def fake_get_agent_tool_assignments(_agent_id: str):
        return {"planning": management.ToolAssignmentState(enabled=True, config={})}

    class FakeRegistry:
        @staticmethod
        async def invalidate_cache(_agent_id: str):
            return None

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeRegistry())

    result = await management.update_tool_enabled(
        management.ToolAvailabilityUpdate(enabled=True),
        id="agent-main",
        tool_identifier="planning-tool-id",
        current_user=_user_principal(),
    )

    assert fake_db.assigned == [("agent-main", "planning")]
    assert result.name == "planning"
    assert result.enabled is True


@pytest.mark.asyncio
async def test_update_tool_enabled_allows_new_active_catalog_tool_for_customized_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_tool = _runtime_tool("future_tool", id="future-tool-id")
    persisted_tool = ToolData(
        id="future-tool-id",
        name="future_tool",
        description="Future tool.",
        function_code="",
        source="system",
        is_active=True,
    )

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return None

        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

    class FakeAgent:
        name = "CustomizedAgent"
        tool_manager = FakeToolManager()
        registered: list[str] = []

        @classmethod
        def register_tool(cls, tool):
            cls.registered.append(tool.name)

    class FakeDB:
        def __init__(self) -> None:
            self.assigned: list[tuple[str, str]] = []

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            self.assigned.append((agent_id, tool_name))
            return True

    fake_db = FakeDB()
    assignment_reads = 0

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return fake_db

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return future_tool, persisted_tool

    async def fake_get_agent_tool_assignments(_agent_id: str):
        nonlocal assignment_reads
        assignment_reads += 1
        assignments = {
            "existing_tool": management.ToolAssignmentState(enabled=False, config={}),
        }
        if assignment_reads > 1:
            assignments["future_tool"] = management.ToolAssignmentState(
                enabled=True,
                config={},
                persisted_tool=persisted_tool,
            )
        return assignments

    class FakeRegistry:
        @staticmethod
        async def invalidate_cache(_agent_id: str):
            return None

    class FakeToolRegistry:
        @staticmethod
        def invalidate_tenant_state():
            return None

    FakeAgent.registered.clear()
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeRegistry())
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())

    result = await management.update_tool_enabled(
        management.ToolAvailabilityUpdate(enabled=True),
        id="customized-agent",
        tool_identifier="future-tool-id",
        current_user=_user_principal(),
    )

    assert fake_db.assigned == [("customized-agent", "future-tool-id")]
    assert FakeAgent.registered == ["future_tool"]
    assert result.name == "future_tool"
    assert result.enabled is True


@pytest.mark.asyncio
async def test_update_tool_enabled_rejects_agent_enable_when_tool_is_globally_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled_tool = _runtime_tool("search_web", description="Search the web.")

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return disabled_tool

    class FakeAgent:
        name = "MainAgent"
        tool_manager = FakeToolManager()

        @staticmethod
        def register_tool(_tool):
            raise AssertionError("globally disabled tools must not be registered on the agent")

    class FakeDB:
        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str) -> bool:
            raise AssertionError("globally disabled tools must not be assigned")

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return FakeDB()

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return disabled_tool, None

    async def fake_get_agent_tool_assignments(_agent_id: str):
        return {
            "search_web": management.ToolAssignmentState(
                enabled=False,
                config={},
                tool_enabled=False,
            )
        }

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_enabled(
            management.ToolAvailabilityUpdate(enabled=True),
            id="agent-main",
            tool_identifier="search-web-tool-id",
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 409
    assert "disabled globally" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_tool_enabled_rejects_stale_agent_enable_when_persisted_tool_is_globally_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled_tool = _runtime_tool("search_web", id="runtime-search-web", description="Search the web.")
    persisted_tool = ToolData(
        id="persisted-search-web",
        name="search_web",
        description="Search the web.",
        function_code="",
        source="system",
        is_active=False,
    )

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return disabled_tool

    class FakeAgent:
        name = "MainAgent"
        tool_manager = FakeToolManager()

        @staticmethod
        def register_tool(_tool):
            raise AssertionError("globally disabled tools must not be registered on stale agents")

    class FakeDB:
        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str) -> bool:
            raise AssertionError("globally disabled tools must not be assigned")

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return FakeDB()

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return disabled_tool, persisted_tool

    async def fake_get_agent_tool_assignments(_agent_id: str):
        return {}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_enabled(
            management.ToolAvailabilityUpdate(enabled=True),
            id="agent-main",
            tool_identifier="persisted-search-web",
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 409
    assert "disabled globally" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_tool_enabled_rejects_unassigned_registry_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    registry_tool = _runtime_tool("search_web", description="Search the web.")

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return None

    class FakeAgent:
        name = "UnrelatedAgent"
        tool_manager = FakeToolManager()

    class FakeDB:
        async def assign_tool_to_agent(self, _agent_id: str, _tool_name: str) -> bool:
            raise AssertionError("unassigned registry tools must not be assigned through the enablement endpoint")

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return FakeDB()

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return registry_tool, None

    async def fake_get_agent_tool_assignments(_agent_id: str):
        return {}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_enabled(
            management.ToolAvailabilityUpdate(enabled=True),
            id="agent-unrelated",
            tool_identifier="search-web-tool-id",
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 404
    assert "Tool assignment 'search_web' not found" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_tool_enabled_rejects_sub_agent_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    sub_agent_entry = _runtime_tool("ResearchAgent", role=ExecutionType.SUB_AGENT)

    class FakeAgent:
        name = "MainAgent"

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        raise AssertionError("sub-agent entries must not touch agent_tools")

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return sub_agent_entry, None

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_enabled(
            management.ToolAvailabilityUpdate(enabled=False),
            id="agent-main",
            tool_identifier="research-agent-id",
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Tool 'research-agent-id' not found"


@pytest.mark.asyncio
async def test_update_tool_approval_rejects_unassigned_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime_tool = _runtime_tool("search_web", description="Search the web.")

    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            return None

    class FakeAgent:
        name = "UnrelatedAgent"
        tool_manager = FakeToolManager()

    class FakeDB:
        async def update_agent_tool_config(self, _agent_id: str, _tool_name: str, _config: dict[str, Any]) -> bool:
            raise AssertionError("approval updates must not create or mutate unassigned tool rows")

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_database():
        return FakeDB()

    async def fake_resolve_tool_for_enablement(_agent, _tool_identifier: str):
        return runtime_tool, None

    async def fake_get_agent_tool_assignments(_agent_id: str):
        return {}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", fake_resolve_tool_for_enablement)
    monkeypatch.setattr(management, "_get_agent_tool_assignments", fake_get_agent_tool_assignments)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool_approval(
            id="agent-unrelated",
            tool_identifier="search-web-tool-id",
            update=management.ToolApprovalUpdate(enabled=True),
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 404
    assert "Tool assignment 'search_web' not found" in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_update_tool_uses_persisted_tool_id(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted = ToolData(
        id="customer-tool-id",
        name="customer_echo",
        description="Old description.",
        function_code="export function customer_echo(value) { return { value }; }",
        created_by_user_id=None,
        source="custom",
        metadata={"version": 1},
        configuration={
            "sandbox_mode": "deno",
            "export_name": "customer_echo",
            "args_schema": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
            },
        },
    )
    updated_data = ToolData(
        id="customer-tool-id",
        name="customer_echo",
        description="New description.",
        function_code="export function customer_echo(account_id) { return { account_id }; }",
        created_by_user_id=None,
        source="custom",
        metadata={"version": 2},
    )
    runtime_tool = _runtime_tool("customer_echo", id="customer-tool-id", description="Old description.")
    updated_runtime_tool = _runtime_tool("customer_echo", id="customer-tool-id", description="New description.")
    get_tool_calls: list[str] = []
    update_calls: list[tuple[str, dict[str, Any]]] = []
    runtime_resolution: dict[str, Any] = {}
    removed_tools: list[str] = []
    registered_tools: list[str] = []
    tenant_state_invalidated = False
    cache_invalidated_for: list[str] = []

    class FakeToolManager:
        @staticmethod
        def get_tool(name: str):
            return runtime_tool if name == "customer_echo" else None

        @staticmethod
        def remove_tool(name: str):
            removed_tools.append(name)
            return True

        @staticmethod
        def replace_tool(tool):
            removed_tools.append("customer_echo")
            registered_tools.append(tool.name)

        @staticmethod
        def get_effective_approval_config(_name: str):
            return None

    class FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-id"
        tool_manager = FakeToolManager()

        @staticmethod
        def register_tool(tool):
            registered_tools.append(tool.name)

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_tool(tool_id: str):
        get_tool_calls.append(tool_id)
        return persisted if tool_id == "customer-tool-id" else None

    async def fake_update_tool(tool_id: str, **kwargs):
        update_calls.append((tool_id, kwargs))
        return updated_data

    def fake_resolve_tool_update_runtime(**kwargs):
        runtime_resolution.update(kwargs)
        return {
            "args_schema": {
                "type": "object",
                "properties": {"account_id": {"type": "integer"}},
                "required": ["account_id"],
            }
        }

    class FakeToolRegistry:
        @staticmethod
        def invalidate_tenant_state():
            nonlocal tenant_state_invalidated
            tenant_state_invalidated = True

    class FakeAgentRegistry:
        @staticmethod
        async def invalidate_cache(agent_id: str):
            cache_invalidated_for.append(agent_id)

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(ToolService, "update_tool", fake_update_tool)
    monkeypatch.setattr(management, "_resolve_tool_update_runtime", fake_resolve_tool_update_runtime)
    monkeypatch.setattr(management, "tool_runtime_from_data", lambda _tool_data: updated_runtime_tool)
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeAgentRegistry())

    result = await management.update_tool(
        management.ToolUpdateRequest(
            description="New description.",
            function_code=updated_data.function_code,
        ),
        id="agent-db-id",
        tool_identifier="customer-tool-id",
        current_user=_user_principal(user_id="admin-user"),
    )

    assert get_tool_calls == ["customer-tool-id"]
    assert update_calls[0][0] == "customer-tool-id"
    assert update_calls[0][1]["description"] == "New description."
    assert runtime_resolution["args_schema"] is None
    assert update_calls[0][1]["configuration_patch"]["args_schema"] == {
        "type": "object",
        "properties": {"account_id": {"type": "integer"}},
        "required": ["account_id"],
    }
    assert removed_tools == ["customer_echo"]
    assert registered_tools == ["customer_echo"]
    assert tenant_state_invalidated is True
    assert cache_invalidated_for == [None]
    assert result.id == "customer-tool-id"
    assert result.description == "New description."


@pytest.mark.asyncio
async def test_update_tool_rejects_name_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            raise AssertionError("name identifiers must not reach runtime name lookup")

    class FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-id"
        tool_manager = FakeToolManager()

    get_tool_calls: list[str] = []

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_tool(tool_id: str):
        get_tool_calls.append(tool_id)
        return None

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)

    with pytest.raises(HTTPException) as exc_info:
        await management.update_tool(
            management.ToolUpdateRequest(description="New description."),
            id="agent-db-id",
            tool_identifier="customer_echo",
            current_user=_user_principal(user_id="admin-user"),
        )

    assert get_tool_calls == ["customer_echo"]
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_update_tool_rejects_deno_fields_on_legacy_python_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted = ToolData(
        id="legacy-tool-id",
        name="legacy_tool",
        description="Legacy tool.",
        function_code="def legacy_tool(value: str): return value",
        source="custom",
        configuration={},
    )
    runtime_tool = _runtime_tool("legacy_tool", id="legacy-tool-id", source="custom")
    agent = SimpleNamespace(
        name="MainAgent",
        _db_agent_id="agent-db-id",
        tool_manager=SimpleNamespace(
            get_tool=lambda name: runtime_tool if name == "legacy_tool" else None,
        ),
    )

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", AsyncMock(return_value=None))
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=persisted))

    with pytest.raises(HTTPException, match="recreated as JavaScript/Deno") as exc_info:
        await management.update_tool(
            management.ToolUpdateRequest(export_name="legacy_tool"),
            id="agent-db-id",
            tool_identifier="legacy-tool-id",
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 422


@pytest.mark.asyncio
async def test_unregister_tool_uses_persisted_tool_id(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted = ToolData(
        id="customer-tool-id",
        name="customer_echo",
        description="Echo a value.",
        function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
        created_by_user_id=None,
        source="custom",
    )
    runtime_tool = _runtime_tool("customer_echo", id="customer-tool-id")
    get_tool_calls: list[str] = []
    removed_tools: list[str] = []
    unassigned_tools: list[tuple[str, str]] = []
    tenant_state_invalidated = False
    cache_invalidated_for: list[str] = []

    class FakeToolManager:
        @staticmethod
        def get_tool(name: str):
            return runtime_tool if name == "customer_echo" else None

        @staticmethod
        def get_tool_by_id(_tool_id: str):
            raise AssertionError("persisted IDs should resolve before runtime ID fallback")

        @staticmethod
        def remove_tool(name: str):
            removed_tools.append(name)
            return True

    class FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-id"
        tool_manager = FakeToolManager()

    class FakeDB:
        @staticmethod
        async def unassign_tool_from_agent(agent_id: str, tool_name: str):
            unassigned_tools.append((agent_id, tool_name))

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_tool(tool_id: str):
        get_tool_calls.append(tool_id)
        return persisted if tool_id == "customer-tool-id" else None

    async def fake_get_database():
        return FakeDB()

    class FakeToolRegistry:
        @staticmethod
        def invalidate_tenant_state():
            nonlocal tenant_state_invalidated
            tenant_state_invalidated = True

    class FakeAgentRegistry:
        @staticmethod
        async def invalidate_cache(agent_id: str):
            cache_invalidated_for.append(agent_id)

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(management, "tool_registry", FakeToolRegistry())
    monkeypatch.setattr(management, "get_agent_registry", lambda: FakeAgentRegistry())

    result = await management.unregister_tool(
        id="agent-db-id",
        tool_identifier="customer-tool-id",
        current_user=_user_principal(),
    )

    assert get_tool_calls == ["customer-tool-id"]
    assert unassigned_tools == [("agent-db-id", "customer-tool-id")]
    assert removed_tools == ["customer_echo"]
    assert tenant_state_invalidated is True
    assert cache_invalidated_for == ["agent-db-id"]
    assert result.message == "Tool 'customer_echo' disabled for agent 'agent-db-id'"


@pytest.mark.asyncio
async def test_unregister_tool_permanent_deletes_when_unassigned(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted = ToolData(
        id="customer-tool-id",
        name="customer_echo",
        description="Echo a value.",
        function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
        created_by_user_id="admin-user",
        source="custom",
    )
    runtime_tool = _runtime_tool("customer_echo", id="customer-tool-id")
    deleted_tool_ids: list[str] = []
    global_cache_invalidated = False

    class FakeToolManager:
        @staticmethod
        def get_tool(name: str):
            return runtime_tool if name == "customer_echo" else None

        @staticmethod
        def remove_tool(name: str):
            assert name == "customer_echo"
            return True

    class FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-id"
        tool_manager = FakeToolManager()

    class FakeDB:
        @staticmethod
        async def unassign_tool_from_agent(agent_id: str, tool_id: str):
            assert agent_id == "agent-db-id"
            assert tool_id == "customer-tool-id"

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_tool(tool_id: str):
        return persisted if tool_id == "customer-tool-id" else None

    async def fake_get_database():
        return FakeDB()

    async def fake_delete_persisted_user_tool_if_unassigned(tool_data):
        assert tool_data is persisted
        deleted_tool_ids.append(tool_data.id)

    async def fake_invalidate_runtime_caches(*_agent_ids: str, tools: bool = False):
        assert tools is True
        nonlocal global_cache_invalidated
        global_cache_invalidated = True

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(
        management,
        "_delete_persisted_user_tool_if_unassigned",
        fake_delete_persisted_user_tool_if_unassigned,
    )
    monkeypatch.setattr(
        management,
        "_invalidate_runtime_caches",
        fake_invalidate_runtime_caches,
    )

    result = await management.unregister_tool(
        id="agent-db-id",
        tool_identifier="customer-tool-id",
        permanent=True,
        current_user=_user_principal(user_id="admin-user"),
    )

    assert deleted_tool_ids == ["customer-tool-id"]
    assert global_cache_invalidated is True
    assert result.message == "Tool 'customer_echo' disabled for agent 'agent-db-id' and deleted"


@pytest.mark.asyncio
async def test_delete_catalog_tool_soft_deletes_unassigned_user_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted = ToolData(
        id="customer-tool-id",
        name="customer_echo",
        description="Echo a value.",
        function_code="def customer_echo(value: str) -> dict:\n    return {'value': value}\n",
        created_by_user_id="admin-user",
        source="custom",
    )
    deleted = False
    global_cache_invalidated = False

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_resolve_persisted_user_tool_for_delete(tool_identifier: str):
        assert tool_identifier == "customer-tool-id"
        return persisted

    async def fake_delete_persisted_user_tool_if_unassigned(tool_data):
        nonlocal deleted
        assert tool_data is persisted
        deleted = True

    async def fake_invalidate_runtime_caches(*_agent_ids: str, tools: bool = False):
        assert tools is True
        nonlocal global_cache_invalidated
        global_cache_invalidated = True

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(
        management,
        "_resolve_persisted_user_tool_for_delete",
        fake_resolve_persisted_user_tool_for_delete,
    )
    monkeypatch.setattr(
        management,
        "_delete_persisted_user_tool_if_unassigned",
        fake_delete_persisted_user_tool_if_unassigned,
    )
    monkeypatch.setattr(
        management,
        "_invalidate_runtime_caches",
        fake_invalidate_runtime_caches,
    )

    result = await management.delete_catalog_tool(
        tool_identifier="customer-tool-id",
        current_user=_user_principal(user_id="admin-user"),
    )

    assert deleted is True
    assert global_cache_invalidated is True
    assert result.message == "Tool 'customer_echo' deleted"


@pytest.mark.asyncio
async def test_unregister_tool_rejects_name_identifier(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeToolManager:
        @staticmethod
        def get_tool(_name: str):
            raise AssertionError("name identifiers must not reach runtime name lookup")

        @staticmethod
        def get_tool_by_id(tool_id: str):
            assert tool_id == "customer_echo"
            return None

    class FakeAgent:
        name = "MainAgent"
        _db_agent_id = "agent-db-id"
        tool_manager = FakeToolManager()

    class FakeDB:
        @staticmethod
        async def unassign_tool_from_agent(_agent_id: str, _tool_name: str):
            raise AssertionError("unknown IDs must not update assignments")

    get_tool_calls: list[str] = []

    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return FakeAgent()

    async def fake_get_tool(tool_id: str):
        get_tool_calls.append(tool_id)
        return None

    async def fake_get_database():
        return FakeDB()

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(management, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(management, "get_database", fake_get_database)
    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)

    with pytest.raises(HTTPException) as exc_info:
        await management.unregister_tool(
            id="agent-db-id",
            tool_identifier="customer_echo",
            current_user=_user_principal(),
        )

    assert get_tool_calls == ["customer_echo"]
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
@requires_deno
async def test_dry_run_validates_js_schema_before_sandbox_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)

    with pytest.raises(HTTPException) as exc_info:
        await management.dry_run_tool(
            ToolDryRunRequest(
                function_code="export function lookup_account(account_name) { return { account_name }; }",
                export_name="lookup_account",
                arguments={},
            ),
            id="agent-main",
            current_user=_user_principal(),
        )

    assert exc_info.value.status_code == 422
    assert "Missing required parameter 'account_name'" in str(exc_info.value.detail)


@pytest.mark.asyncio
@requires_deno
async def test_dry_run_executes_the_exported_js_function(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_agent_control_plane_admin(_current_user):
        return None

    async def fake_execute_securely(self, arguments, _context):  # noqa: ARG001
        return {"account_name": arguments["account_name"]}

    monkeypatch.setattr(management, "_require_agent_control_plane_admin", fake_require_agent_control_plane_admin)
    monkeypatch.setattr(tool_module.Tool, "_execute_securely", fake_execute_securely)

    response = await management.dry_run_tool(
        ToolDryRunRequest(
            function_code=(
                "/** @param account_name - Account name. */\n"
                "export function lookup_account(account_name) { return { account_name }; }"
            ),
            export_name="lookup_account",
            arguments={"account_name": "Acme"},
        ),
        id="agent-main",
        current_user=_user_principal(),
    )

    assert response["success"] is True
    assert response["result"] == {"account_name": "Acme"}


def _fake_mcp_tool(*, server_id: str | None) -> SimpleNamespace:
    """Minimal runtime-tool stand-in carrying just what _build_tool_info reads."""
    return SimpleNamespace(
        id="tool-1",
        name="mcp_linear_get_issue",
        description="Get a Linear issue",
        auth=None,
        supports_async=False,
        group="MCP",
        timeline_source="mcp",
        tags=[],
        icon=None,
        icon_variant=None,
        icon_color=None,
        animation_type=None,
        show_in_timeline=True,
        show_in_panel=False,
        client_dependencies=[],
        credentials=None,
        version=1,
        updated_at=None,
        execution_timeout=10.0,
        label=None,
        persistent_metadata={},
        source="mcp_server",
        function_code=None,
        input_schema_openai={"type": "object", "properties": {}},
        approval_config=None,
        role=ExecutionType.TOOL,
        mcp_config=None if server_id is None else SimpleNamespace(server_id=server_id),
    )


@pytest.mark.asyncio
async def test_build_tool_info_exposes_mcp_server_from_batch_map() -> None:
    tool = _fake_mcp_tool(server_id="srv-123")

    info = await management._build_tool_info(
        tool, agent=None, agent_id=None, enabled=True, mcp_server_names={"srv-123": "Linear"}, resource_graph={}
    )

    assert info.source == "mcp_server"
    assert info.mcp_server_id == "srv-123"
    assert info.mcp_server_name == "Linear"


@pytest.mark.asyncio
async def test_build_tool_info_resolves_mcp_server_without_map(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _fake_mcp_tool(server_id="srv-123")

    async def _get_server(server_id: str) -> Any:
        assert server_id == "srv-123"
        return SimpleNamespace(id="srv-123", display_name="Linear")

    monkeypatch.setattr(management.McpService, "get_server", _get_server)

    # No batch map (single-tool endpoint path) -> falls back to one get_server lookup.
    info = await management._build_tool_info(tool, agent=None, agent_id=None, enabled=True, resource_graph={})

    assert info.mcp_server_id == "srv-123"
    assert info.mcp_server_name == "Linear"


@pytest.mark.asyncio
async def test_build_tool_info_non_mcp_tool_has_no_server() -> None:
    tool = SimpleNamespace(
        id="tool-2",
        name="calculator",
        description="Adds numbers",
        auth=None,
        supports_async=False,
        group="Calculator",
        timeline_source=None,
        tags=[],
        icon=None,
        show_in_timeline=True,
        show_in_panel=False,
        client_dependencies=[],
        credentials=None,
        version=1,
        updated_at=None,
        execution_timeout=10.0,
        label=None,
        persistent_metadata={},
        source="custom",
        function_code="def calculator():\n    return 1\n",
        input_schema_openai={"type": "object", "properties": {}},
        approval_config=None,
        role=ExecutionType.TOOL,
    )

    info = await management._build_tool_info(tool, agent=None, agent_id=None, enabled=True, resource_graph={})

    assert info.source != "mcp_server"
    assert info.mcp_server_id is None
    assert info.mcp_server_name is None


# =============================================================================
# Custom-tool delete permission (creator-or-admin) + creator field exposure
# =============================================================================


def _custom_tool(
    *,
    tool_id: str = "custom-tool-id",
    name: str = "custom_echo",
    created_by_user_id: str | None = "auth0|creator",
    source: str = "custom",
) -> ToolData:
    return ToolData(
        id=tool_id,
        name=name,
        description=f"{name} tool.",
        function_code=f"def {name}(value: str):\n    return value\n",
        created_by_user_id=created_by_user_id,
        source=source,
    )


def _install_delete_stubs(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tool: ToolData,
    is_admin: bool,
) -> dict[str, bool]:
    """Stub tool lookup, admin resolution, and the actual delete side effects.

    Returns a mutable record so tests can assert whether the destructive
    delete path was reached, keeping the assertions on the permission outcome
    rather than on persistence internals.
    """
    calls = {"deleted": False}

    async def fake_get_tool(_tool_id: str, *, session=None):
        return tool if _tool_id == tool.id else None

    async def fake_get_tool_by_name(_name: str, *, include_inactive: bool = False):
        return tool if _name == tool.name else None

    async def fake_is_tenant_admin_principal(_current_user, *, detail: str) -> bool:
        return is_admin

    async def fake_delete(persisted: ToolData) -> None:
        calls["deleted"] = True

    async def fake_invalidate(**_kwargs) -> None:
        return None

    monkeypatch.setattr(ToolService, "get_tool", fake_get_tool)
    monkeypatch.setattr(ToolService, "get_tool_by_name", fake_get_tool_by_name)
    monkeypatch.setattr(management, "is_tenant_admin_principal", fake_is_tenant_admin_principal)
    monkeypatch.setattr(management, "_delete_persisted_user_tool_if_unassigned", fake_delete)
    monkeypatch.setattr(management, "_invalidate_runtime_caches", fake_invalidate)
    return calls


@pytest.mark.asyncio
async def test_delete_catalog_tool_allows_creator(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _custom_tool(created_by_user_id="auth0|creator")
    calls = _install_delete_stubs(monkeypatch, tool=tool, is_admin=False)

    result = await management.delete_catalog_tool(
        tool_identifier=tool.id,
        current_user=_user_principal(user_id="auth0|creator"),
    )

    assert calls["deleted"] is True
    assert result.message == f"Tool '{tool.name}' deleted"


@pytest.mark.asyncio
async def test_delete_catalog_tool_rejects_other_non_admin_user(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _custom_tool(created_by_user_id="auth0|creator")
    calls = _install_delete_stubs(monkeypatch, tool=tool, is_admin=False)

    with pytest.raises(HTTPException) as exc_info:
        await management.delete_catalog_tool(
            tool_identifier=tool.id,
            current_user=_user_principal(user_id="auth0|someone-else"),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Only a custom tool's creator or a tenant admin may delete it."
    assert calls["deleted"] is False


@pytest.mark.asyncio
async def test_delete_catalog_tool_allows_tenant_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    tool = _custom_tool(created_by_user_id="auth0|creator")
    calls = _install_delete_stubs(monkeypatch, tool=tool, is_admin=True)

    result = await management.delete_catalog_tool(
        tool_identifier=tool.id,
        current_user=_user_principal(user_id="auth0|tenant-admin"),
    )

    assert calls["deleted"] is True
    assert result.message == f"Tool '{tool.name}' deleted"


@pytest.mark.asyncio
async def test_delete_catalog_tool_rejects_non_custom_tool_even_for_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _custom_tool(name="system_echo", source="system", created_by_user_id=None)
    calls = _install_delete_stubs(monkeypatch, tool=tool, is_admin=True)

    with pytest.raises(HTTPException) as exc_info:
        await management.delete_catalog_tool(
            tool_identifier=tool.id,
            current_user=_user_principal(user_id="auth0|tenant-admin"),
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Only custom tools can be deleted"
    assert calls["deleted"] is False


@pytest.mark.asyncio
async def test_build_tool_info_exposes_created_by_user_id_for_custom_tool() -> None:
    runtime_tool = _runtime_tool("custom_echo", source="custom")
    persisted = _custom_tool(name="custom_echo", created_by_user_id="auth0|creator")

    info = await management._build_tool_info(
        runtime_tool, agent=None, agent_id=None, enabled=True, persisted_tool=persisted, resource_graph={}
    )

    assert info.source == "custom"
    assert info.created_by_user_id == "auth0|creator"


@pytest.mark.parametrize("path", ["/tools/catalog/summaries", "/tools/catalog/00000000-0000-0000-0000-000000000001"])
async def test_catalog_read_routes_reject_non_admin_before_database_work(monkeypatch, path):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from tests.fixtures.principals import authenticated_principal_fixture

    async def forbidden():
        raise AssertionError("Denied catalog reads must not acquire a database connection")

    monkeypatch.setattr(management, "get_database", forbidden)
    app = FastAPI()
    app.include_router(management.router)
    app.dependency_overrides[management.get_current_user] = lambda: authenticated_principal_fixture(
        user_id="auth0|non-admin", tenant_name="catalog-contract", token_scopes=[]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.get("/agent" + path)
    assert response.status_code == 403
    assert response.json() == {"detail": "Tenant admin permission required for agent control-plane changes."}


async def test_catalog_detail_rejects_malformed_identifier_before_database_work(monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from tests.fixtures.principals import authenticated_principal_fixture

    async def forbidden():
        raise AssertionError("Malformed identifiers must fail before acquiring a connection")

    monkeypatch.setattr(management, "get_database", forbidden)
    app = FastAPI()
    app.include_router(management.router)
    app.dependency_overrides[management.get_current_user] = lambda: authenticated_principal_fixture(
        user_id="auth0|admin", tenant_name="catalog-contract", token_scopes=["agentflow:admin"]
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture") as client:
        response = await client.get("/agent/tools/catalog/not-a-uuid")
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "uuid_parsing"


def _wire_runtime_less_catalog(monkeypatch, rows: list[ToolData]) -> None:
    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

    summary_keys = ("display_name", "group", "tags", "icon", "icon_color", "icon_variant")
    metadata = [
        ToolCatalogRow(
            id=row.id,
            name=row.name,
            description=row.description,
            source=row.source,
            created_by_user_id=row.created_by_user_id,
            is_active=row.is_active,
            configuration={
                key: value
                for key, value in (row.configuration or {}).items()
                if key in (*summary_keys, "require_approval", "approval_timeout")
            },
            default_requires_approval=False,
            is_custom_api=False,
        )
        for row in rows
    ]
    db = SimpleNamespace(async_session_factory=lambda: _Session())
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", AsyncMock())
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", AsyncMock())
    monkeypatch.setattr(management, "_mcp_server_name_map", AsyncMock(return_value={}))
    monkeypatch.setattr(management, "_active_agents_by_tool_id", AsyncMock(return_value={}))
    monkeypatch.setattr(management, "_tool_integration_availability_map_for_response", AsyncMock(return_value={}))
    monkeypatch.setattr(management.tool_registry, "get_tool", lambda _name: None)
    monkeypatch.setattr(management.tool_registry, "list_all_tools", lambda: [])
    monkeypatch.setattr(ToolService, "list_tools", AsyncMock(return_value=rows))
    monkeypatch.setattr(ToolService, "list_catalog_metadata", AsyncMock(return_value=metadata))


def _runtime_less_tool(name: str, *, description: str | None = "Fixture", **configuration: Any) -> ToolData:
    return ToolData(
        id=str(uuid5(NAMESPACE_DNS, name)),
        name=name,
        description=description,
        function_code="async def run():\n    return 'ok'\n",
        configuration=configuration,
    )


@pytest.mark.parametrize(
    "invalid_approval",
    [{"require_approval": "true"}, {"require_approval": True, "approval_timeout": 5}],
    ids=["non_boolean_require_approval", "approval_timeout_out_of_range"],
)
async def test_tool_summaries_skip_the_invalid_approval_rows_the_full_list_skips(monkeypatch, invalid_approval):
    rows = [_runtime_less_tool("summary_good"), _runtime_less_tool("summary_bad", **invalid_approval)]
    _wire_runtime_less_catalog(monkeypatch, rows)

    legacy = await management.list_global_tools(include_disabled=True, current_user=SimpleNamespace())
    summaries = await management.list_global_tool_summaries(include_disabled=True, current_user=SimpleNamespace())

    assert [tool.name for tool in legacy] == ["summary_good"]
    assert [tool.name for tool in summaries] == ["summary_good"]


async def test_tool_summaries_keep_failing_for_invalid_approval_on_a_registered_tool(monkeypatch):
    rows = [_runtime_less_tool("summary_registered", require_approval="true")]
    _wire_runtime_less_catalog(monkeypatch, rows)
    runtime = _runtime_tool("summary_registered", source="custom")
    monkeypatch.setattr(management.tool_registry, "get_tool", lambda _name: runtime)
    monkeypatch.setattr(management.tool_registry, "list_all_tools", lambda: [runtime])

    for read in (management.list_global_tools, management.list_global_tool_summaries):
        with pytest.raises(HTTPException) as raised:
            await read(include_disabled=True, current_user=SimpleNamespace())
        assert raised.value.status_code == 500


@pytest.mark.parametrize("description", [None, ""])
async def test_tool_summaries_describe_runtime_less_rows_like_the_full_list(monkeypatch, description):
    _wire_runtime_less_catalog(monkeypatch, [_runtime_less_tool("summary_undescribed", description=description)])

    legacy = await management.list_global_tools(include_disabled=True, current_user=SimpleNamespace())
    summaries = await management.list_global_tool_summaries(include_disabled=True, current_user=SimpleNamespace())

    assert legacy[0].description == "Executable: summary_undescribed"
    assert [tool.model_dump() for tool in summaries] == [
        {key: getattr(tool, key) for key in management.ToolSummary.model_fields} for tool in legacy
    ]


# The order ``ToolInfo`` had before the catalog summary existed. Pydantic
# serializes (and documents in OpenAPI) fields in declaration order, so this is
# the key order of every existing tool response.
_TOOL_INFO_FIELD_ORDER = (
    "id",
    "name",
    "display_name",
    "description",
    "parameters",
    "parameter_type_hints",
    "group",
    "tags",
    "icon",
    "icon_type",
    "icon_url",
    "icon_display",
    "icon_variant",
    "icon_color",
    "animation_type",
    "timeline_source",
    "show_in_timeline",
    "show_in_panel",
    "runtime_visibility",
    "examples",
    "requires_approval",
    "execution_timeout",
    "execution_timeout_overridden",
    "enabled",
    "assignment_enabled",
    "runtime_available",
    "auth",
    "supports_async",
    "client_dependencies",
    "integration_dependencies",
    "integration_availability",
    "has_credentials",
    "source",
    "created_by_user_id",
    "default_for_new_agent",
    "required_for",
    "required_tools",
    "required_skills",
    "required_artifacts",
    "available_during",
    "required_by",
    "automatically_attached",
    "agents",
    "mcp_server_id",
    "mcp_server_name",
    "revision",
    "version",
    "updated_at",
)


def test_tool_info_keeps_its_field_order():
    assert tuple(management.ToolInfo.model_fields) == _TOOL_INFO_FIELD_ORDER

    tool = management.ToolInfo(id="tool-1", name="lookup", display_name="Lookup", enabled=True, source="system")
    assert tuple(tool.model_dump()) == _TOOL_INFO_FIELD_ORDER
    assert tuple(management.ToolInfo.model_json_schema()["properties"]) == _TOOL_INFO_FIELD_ORDER


def test_tool_summary_fields_are_a_typed_subset_of_tool_info():
    full = management.ToolInfo.model_fields

    assert set(management.ToolSummary.model_fields) <= set(full)
    for name, field in management.ToolSummary.model_fields.items():
        assert field.annotation == full[name].annotation, name
        assert field.is_required() == full[name].is_required(), name
        assert field.get_default(call_default_factory=True) == full[name].get_default(call_default_factory=True), name


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["disable_assignment", "unregister", "disable_catalog"])
async def test_required_tool_removal_returns_conflict_without_removing_runtime_tool(monkeypatch, operation):
    runtime_tool = _runtime_tool("get_cached_result", description="Recover a result")
    persisted = ToolData(
        id=str(uuid4()), name="get_cached_result", description="Recover a result", function_code="", source="system"
    )
    manager = Mock()
    manager.get_tool.return_value = runtime_tool
    agent = SimpleNamespace(name="MainAgent", _db_agent_id="agent-main", tool_manager=manager)
    detail = "Tool 'get_cached_result' is required for Conversation history"
    db = SimpleNamespace(unassign_tool_from_agent=AsyncMock(side_effect=RequiredToolError(detail)))
    monkeypatch.setattr(management, "_require_agent_control_plane_admin", AsyncMock())
    monkeypatch.setattr(management, "_ensure_tool_catalog_for_settings", AsyncMock())
    monkeypatch.setattr(management, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management, "_resolve_tool_for_enablement", AsyncMock(return_value=(runtime_tool, persisted)))
    monkeypatch.setattr(
        management, "_resolve_global_tool_for_enablement", AsyncMock(return_value=(persisted, runtime_tool))
    )
    monkeypatch.setattr(
        management,
        "_get_agent_tool_assignments",
        AsyncMock(
            return_value={
                "get_cached_result": management.ToolAssignmentState(enabled=True, config={}, tool_id=persisted.id),
            }
        ),
    )
    monkeypatch.setattr(ToolService, "get_tool", AsyncMock(return_value=persisted))
    monkeypatch.setattr(ToolService, "set_tool_active", AsyncMock(side_effect=RequiredToolError(detail)))
    with pytest.raises(HTTPException) as raised:
        if operation == "disable_catalog":
            await management.update_global_tool_enabled(
                management.ToolAvailabilityUpdate(enabled=False), persisted.id, _user_principal()
            )
        elif operation == "unregister":
            await management.unregister_tool("agent-main", persisted.id, False, _user_principal())
        else:
            await management.update_tool_enabled(
                management.ToolAvailabilityUpdate(enabled=False), "agent-main", persisted.id, _user_principal()
            )
    assert raised.value.status_code == 409
    assert raised.value.detail == detail
    manager.remove_tool.assert_not_called()

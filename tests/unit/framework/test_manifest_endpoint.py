"""Tests for the agent manifest endpoint prompt-block surface.

Skills + artifacts assignments are now junction-table-only; the manifest's
``artifacts(db, agent_id)`` and ``skills(db, agent_id)`` helpers require a
real DB and are exercised by component tests instead.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.endpoints import manifests as manifest_endpoint
from app.endpoints.manifests import artifacts, prompts, sub_agents, tools
from framework.artifacts import Artifact, specs as artifact_specs
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.models.enums import ExecutionType
import framework.prompts  # noqa: F401 — triggers content discovery
from framework.tools.integration_dependencies import (
    TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
    ToolIntegrationDependency,
)
from framework.tools.tool import Tool

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

_NO_APPROVAL = {"mode": "none", "pre_authorizable": False, "asks_when": None, "fingerprint": None}


def test_prompts_for_main_agent_includes_core_blocks() -> None:
    result = prompts("MainAgent", role=ExecutionType.AGENT)
    static_names = [b["name"] for b in result["static"]]
    assert "soul" in static_names
    assert "role" in static_names
    assert "ui_core" in static_names
    orders = [b["order"] for b in result["static"] if b["order"] is not None]
    assert orders == sorted(orders)


def test_prompts_dynamic_blocks_surfaced_for_main_agent() -> None:
    result = prompts("MainAgent", role=ExecutionType.AGENT)
    names = [b["name"] for b in result["dynamic"]]
    assert "available_knowledge_bases" in names


def test_tools_returns_id_name_description_auth_async_shape() -> None:
    """`tools(agent)` projects each registered tool to the manifest metadata contract."""
    # MagicMock treats `name=` as a special kwarg (sets the mock's repr name),
    # so set .name via attribute assignment after construction.
    tool_a = MagicMock(id="tool-uuid-a", description="Send an email", role=ExecutionType.TOOL)
    tool_a.name = "send_email"
    tool_a.approval_config = None
    tool_a.approval_condition = None
    tool_a.automated_runs = True
    tool_a.auth = "service"
    tool_a.supports_async = True
    tool_a.client_dependencies = ("graphql",)
    tool_a.integration_dependencies = ()
    tool_a.toolkit_integration_dependencies = ()
    tool_b = MagicMock(id="tool-uuid-b", spec=["id", "name", "role", "auth", "supports_async", "automated_runs"])
    tool_b.name = "lookup_contact"
    tool_b.role = ExecutionType.TOOL
    tool_b.auth = None
    tool_b.supports_async = False
    tool_b.integration_dependencies = ()
    tool_b.toolkit_integration_dependencies = ()
    tool_b.automated_runs = True
    fake_agent = MagicMock()
    fake_agent.tool_manager.get_effective_approval_config.return_value = None
    fake_agent.get_tools.return_value = [tool_a, tool_b]

    result = tools(fake_agent)

    assert result == [
        {
            "id": "tool-uuid-a",
            "name": "send_email",
            "description": "Send an email",
            "auth": "service",
            "supports_async": True,
            "client_dependencies": ["graphql"],
            "integration_dependencies": [],
            "approval": _NO_APPROVAL,
            "automated_runs": True,
        },
        {
            "id": "tool-uuid-b",
            "name": "lookup_contact",
            "description": None,
            "auth": None,
            "supports_async": False,
            "client_dependencies": [],
            "integration_dependencies": [],
            "approval": _NO_APPROVAL,
            "automated_runs": True,
        },
    ]


def test_tools_manifest_filters_policy_hidden_tools_without_mutating_runtime_agent() -> None:
    visible = MagicMock(id="tool-visible", description="Visible", role=ExecutionType.TOOL)
    visible.name = "visible_tool"
    visible.approval_config = None
    visible.approval_condition = None
    visible.automated_runs = True
    visible.auth = None
    visible.supports_async = False
    visible.client_dependencies = ()
    visible.integration_dependencies = ()
    visible.toolkit_integration_dependencies = ()
    hidden = MagicMock(id="tool-hidden", description="Hidden", role=ExecutionType.TOOL)
    hidden.name = "hidden_tool"
    hidden.approval_config = None
    hidden.approval_condition = None
    hidden.automated_runs = True
    hidden.auth = None
    hidden.supports_async = False
    hidden.client_dependencies = ()
    hidden.integration_dependencies = ()
    hidden.toolkit_integration_dependencies = ()
    fake_agent = MagicMock()
    fake_agent.tool_manager.get_effective_approval_config.return_value = None
    fake_agent.get_tools.return_value = [visible, hidden]
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_tools={hidden.name})

        result = tools(fake_agent)
    finally:
        extension_contribution_registry.restore(snapshot)

    assert [entry["name"] for entry in result] == [visible.name]
    assert fake_agent.get_tools.return_value == [visible, hidden]


def test_tools_manifest_includes_catalog_visible_integration_dependencies() -> None:
    tool_entry = MagicMock(id="tool-uuid-a", description="Search", role=ExecutionType.TOOL)
    tool_entry.name = "search_web"
    tool_entry.approval_config = None
    tool_entry.approval_condition = None
    tool_entry.automated_runs = True
    tool_entry.auth = "service"
    tool_entry.supports_async = False
    tool_entry.client_dependencies = ()
    tool_entry.integration_dependencies = (
        ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),
        ToolIntegrationDependency(
            provider_id="reddit",
            capability="social_discussions",
            visibility=TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
        ),
    )
    fake_agent = MagicMock()
    fake_agent.tool_manager.get_effective_approval_config.return_value = None
    fake_agent.get_tools.return_value = [tool_entry]

    assert tools(fake_agent) == [
        {
            "id": "tool-uuid-a",
            "name": "search_web",
            "description": "Search",
            "auth": "service",
            "supports_async": False,
            "client_dependencies": [],
            "integration_dependencies": [
                {
                    "provider_id": "perplexity",
                    "required": True,
                    "visibility": "catalog",
                    "capability": "web_search",
                }
            ],
            "approval": _NO_APPROVAL,
            "automated_runs": True,
        }
    ]


def test_tools_manifest_keeps_dynamic_tool_dependency_metadata_non_secret() -> None:
    dynamic_tool = Tool(
        name="tenant_dynamic_search",
        description="Tenant-created search tool",
        func=lambda query: {"query": query},
        auth="service",
        client_dependencies=("graphql",),
        integration_dependencies=(
            {"provider_id": "perplexity", "capability": "web_search"},
            {
                "provider_id": "reddit",
                "capability": "social_discussions",
                "visibility": TOOL_INTEGRATION_DEPENDENCY_VISIBILITY_RUNTIME,
            },
        ),
    )
    fake_agent = MagicMock()
    fake_agent.tool_manager.get_effective_approval_config.return_value = None
    fake_agent.get_tools.return_value = [dynamic_tool]

    [payload] = tools(fake_agent)

    assert payload == {
        "id": dynamic_tool.id,
        "name": "tenant_dynamic_search",
        "description": "Tenant-created search tool",
        "auth": "service",
        "supports_async": False,
        "client_dependencies": ["graphql"],
        "integration_dependencies": [
            {
                "provider_id": "perplexity",
                "required": True,
                "visibility": "catalog",
                "capability": "web_search",
            }
        ],
        "approval": _NO_APPROVAL,
        "automated_runs": True,
    }
    assert "credentials" not in payload


def test_tools_excludes_sub_agents_registered_in_same_manager() -> None:
    """Sub-agents share the ToolManager with Tools since #353; they must not
    appear in the ``tools`` manifest section — they'd show up duplicated
    under a per-process Tool UUID that isn't valid at any API boundary.
    The dedicated ``sub_agents`` section surfaces them with the DB ID.
    """
    real_tool = MagicMock(id="real-uuid", description="Real tool", role=ExecutionType.TOOL)
    real_tool.name = "send_email"
    real_tool.approval_config = None
    real_tool.approval_condition = None
    real_tool.automated_runs = True
    real_tool.auth = None
    real_tool.supports_async = False
    real_tool.client_dependencies = ()
    real_tool.integration_dependencies = ()
    real_tool.toolkit_integration_dependencies = ()
    sub_agent_entry = MagicMock(id="sub-runtime-uuid", description="A sub-agent", role=ExecutionType.SUB_AGENT)
    sub_agent_entry.name = "EmailSubAgent"
    fake_agent = MagicMock()
    fake_agent.tool_manager.get_effective_approval_config.return_value = None
    fake_agent.get_tools.return_value = [real_tool, sub_agent_entry]

    result = tools(fake_agent)

    assert result == [
        {
            "id": "real-uuid",
            "name": "send_email",
            "description": "Real tool",
            "auth": None,
            "supports_async": False,
            "client_dependencies": [],
            "integration_dependencies": [],
            "approval": _NO_APPROVAL,
            "automated_runs": True,
        },
    ]


@pytest.mark.asyncio
async def test_artifacts_manifest_includes_event_only_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = Artifact(
        id="44444444-5555-6666-7777-888888888888",
        name="event_fixture",
        description="Event fixture",
        body="",
        label="Event fixture",
        icon="activity",
        default_status="Loaded",
        in_progress_status="Loading",
    )

    async def _list_artifacts(*, db, agent_id: str) -> list[Artifact]:
        return [spec]

    monkeypatch.setattr(manifest_endpoint, "list_artifacts", _list_artifacts)
    monkeypatch.setitem(
        artifact_specs._EVENT_ACTIONS,
        "event_fixture",
        frozenset({"item_created", "item_deleted", "item_updated"}),
    )

    result = await artifacts(db=object(), agent_id="agent-1")

    assert result[0]["actions"] == ["item_created", "item_deleted", "item_updated"]
    assert result[0]["action_metadata"]["item_created"] == {
        "route": "event",
        "triggers_follow_up": False,
    }


@pytest.mark.asyncio
async def test_artifacts_manifest_filters_policy_hidden_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    visible = Artifact(
        id="44444444-5555-6666-7777-888888888888",
        name="visible_artifact",
        description="Visible",
        body="",
        label="Visible",
        icon="activity",
        default_status="Ready",
        in_progress_status="Loading",
    )
    hidden = Artifact(
        id="55555555-6666-7777-8888-999999999999",
        name="hidden_artifact",
        description="Hidden",
        body="",
        label="Hidden",
        icon="activity",
        default_status="Ready",
        in_progress_status="Loading",
    )

    async def _list_artifacts(*, db, agent_id: str) -> list[Artifact]:
        return [visible, hidden]

    monkeypatch.setattr(manifest_endpoint, "list_artifacts", _list_artifacts)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_artifacts={hidden.name})

        result = await artifacts(db=object(), agent_id="agent-1")
    finally:
        extension_contribution_registry.restore(snapshot)

    assert [entry["name"] for entry in result] == [visible.name]


@pytest.mark.asyncio
async def test_artifacts_manifest_prefers_backend_actions_for_backend_routed_artifacts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = Artifact(
        id="55555555-6666-7777-8888-999999999999",
        name="podcast_episode",
        description="Podcast episode",
        body="",
        label="Podcast Episode",
        icon="waveform-lines",
        default_status="Ready",
        in_progress_status="Generating",
    )

    async def _list_artifacts(*, db, agent_id: str) -> list[Artifact]:
        return [spec]

    monkeypatch.setattr(manifest_endpoint, "list_artifacts", _list_artifacts)

    result = await artifacts(db=object(), agent_id="agent-1")

    assert result[0]["actions"] == ["regenerate"]
    assert result[0]["action_metadata"]["regenerate"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/podcast-episode/regenerate",
    }


def test_sub_agents_prefers_db_id_for_run_endpoint_compatibility() -> None:
    """Sub-agent IDs must be the DB UUID so the run endpoint can look them up.

    The ``/agents/{agent_id}/sub-agents/{sub_agent_id}/run`` handler calls
    ``agent.get_sub_agent(subagent_id)`` which looks up by DB agent_id
    (``_db_agent_id``), not the in-process runtime UUID. If the manifest
    surfaced the runtime UUID as ``id``, clients would call run and hit 404.
    """
    db_backed = MagicMock()
    db_backed._db_agent_id = "db-uuid-1"
    db_backed.id = "runtime-uuid-1"
    db_backed.name = "EmailAgent"
    db_backed.approval_config = None
    db_backed.approval_condition = None
    db_backed.automated_runs = True
    db_backed.description = "Writes emails"

    runtime_only = MagicMock()
    runtime_only._db_agent_id = None
    runtime_only.id = "runtime-uuid-2"
    runtime_only.name = "LocalSub"
    runtime_only.approval_config = None
    runtime_only.approval_condition = None
    runtime_only.automated_runs = True
    runtime_only.description = None

    fake_agent = MagicMock()
    fake_agent.tool_manager.get_effective_approval_config.return_value = None
    fake_agent.tool_manager.iter_sub_agents.return_value = [db_backed, runtime_only]

    result = sub_agents(fake_agent)

    assert result == [
        {
            "id": "db-uuid-1",
            "name": "EmailAgent",
            "description": "Writes emails",
            "approval": _NO_APPROVAL,
            "automated_runs": True,
        },
        {
            "id": "runtime-uuid-2",
            "name": "LocalSub",
            "description": None,
            "approval": _NO_APPROVAL,
            "automated_runs": True,
        },
    ]


def test_manifest_reads_bind_catalog_scope_and_admit_the_agent_chat_scope() -> None:
    path = "/agents/{agent_id}/manifest"
    from app.endpoints.catalog_scope import get_catalog_inspection_principal
    from app.endpoints.principal_guards import MACHINE_AGENT_CHAT_SCOPE
    from app.middleware.auth0_middleware import get_current_principal

    (route,) = [route for route in manifest_endpoint.router.routes if route.path == path]

    def walk(dependant):
        yield dependant
        for child in dependant.dependencies:
            yield from walk(child)

    chain = list(walk(route.dependant))
    assert any(dependant.call is get_catalog_inspection_principal for dependant in chain)
    principal_reads = [dependant for dependant in chain if dependant.call is get_current_principal]
    assert principal_reads
    assert all(MACHINE_AGENT_CHAT_SCOPE in dependant.oauth_scopes for dependant in principal_reads)

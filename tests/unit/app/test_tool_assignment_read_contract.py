"""Assigned-tool reads tolerate legacy rows they do not materialize and keep the registry's 503 contract."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from sqlalchemy.exc import OperationalError

from app.endpoints import management
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.models.agent_models import AgentConfig
from framework.services.agent_catalog_service import agent_catalog_entry
from framework.services.resource_dependencies import resource_dependencies
from framework.tools import assigned_catalog
from framework.tools.catalog import MCP_SERVER_TOOL_SOURCE

pytestmark = pytest.mark.unit

AGENT_ID = "11111111-1111-1111-1111-111111111111"


def _row(
    name: str,
    *,
    configuration,
    is_active: bool = True,
    tool_is_active: bool = True,
    metadata=None,
    source: str = "custom",
):
    """One agent_tools JOIN tools row with the columns the assignment read selects."""
    now = datetime.now(UTC)
    return SimpleNamespace(
        agent_id=AGENT_ID,
        is_active=is_active,
        config={},
        tool_id=f"id-{name}",
        persisted_tool_name=name,
        description=None,
        function_code=None,
        configuration=configuration,
        created_by_user_id=None,
        tool_is_active=tool_is_active,
        source=source,
        created_at=now,
        updated_at=now,
        metadata=metadata or {},
    )


def _wire_rows(monkeypatch, rows, *, failure: Exception | None = None):
    async def read_skill_dependency_graph(_session):
        return resource_dependencies()

    monkeypatch.setattr(management, "read_skill_dependency_graph", read_skill_dependency_graph)

    class _Session:
        async def connection(self, **_kwargs):
            return self

        async def execute(self, *_args, **_kwargs):
            if failure is not None:
                raise failure
            return SimpleNamespace(fetchall=lambda: rows)

    @asynccontextmanager
    async def async_session_factory():
        yield _Session()

    async def get_database():
        return SimpleNamespace(async_session_factory=async_session_factory)

    monkeypatch.setattr(management, "get_database", get_database)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legacy",
    [
        _row("legacy", configuration=[], is_active=False),
        _row("legacy", configuration="", is_active=False),
        _row("legacy", configuration=[1], is_active=False),
        _row("legacy", configuration=[], tool_is_active=False),
    ],
    ids=["disabled-empty-array", "disabled-empty-string", "disabled-array", "inactive-tool"],
)
async def test_non_object_catalog_configuration_on_an_unmaterialized_row_does_not_fail_the_read(monkeypatch, legacy):
    _wire_rows(monkeypatch, [_row("good_tool", configuration={"x": 1}), legacy])

    assignments = await management._get_agent_tool_assignments(AGENT_ID)

    assert assignments["good_tool"].enabled is True
    assert assignments["legacy"].enabled is False
    assert assignments["legacy"].persisted_tool.configuration == {}


@pytest.mark.asyncio
async def test_tombstoned_tool_with_non_object_catalog_configuration_is_skipped(monkeypatch):
    tombstone = _row(
        "legacy",
        configuration=[],
        is_active=False,
        tool_is_active=False,
        metadata={management.TOOL_INACTIVE_REASON_KEY: management.TOOL_INACTIVE_REASON_DELETED},
    )
    _wire_rows(monkeypatch, [_row("good_tool", configuration={"x": 1}), tombstone])

    assert set(await management._get_agent_tool_assignments(AGENT_ID)) == {"good_tool"}


@pytest.mark.asyncio
async def test_non_object_catalog_configuration_on_an_enabled_assignment_still_fails_closed(monkeypatch):
    _wire_rows(monkeypatch, [_row("broken", configuration=[])])

    with pytest.raises(HTTPException) as raised:
        await management._get_agent_tool_assignments(AGENT_ID)

    assert raised.value.status_code == 500
    assert "tools.configuration for tool 'broken'" in raised.value.detail


UNBUILDABLE_MCP_CONFIGURATION = {
    "require_approval": "yes",
    "mcp": {
        "server_id": "22222222-2222-2222-2222-222222222222",
        "remote_tool_name": "do_thing",
        "input_schema": {"type": "object", "properties": {}},
        "tool_digest": "a" * 64,
        "credential_scope_policy": "user_required",
        "catalog_status": "active",
    },
}


def _wire_agent(monkeypatch):
    async def entry(agent_id, **_kwargs):
        return agent_catalog_entry(AgentConfig(id=agent_id, name="Custom Helper", is_system_agent=False))

    async def all_available(tools, **_kwargs):
        return tools

    async def no_tool(_tool_id, **_kwargs):
        return None

    monkeypatch.setattr(management, "get_active_agent_catalog_entry", entry)
    monkeypatch.setattr(assigned_catalog, "filter_required_integration_tools", all_available)
    monkeypatch.setattr(management.ToolService, "get_tool", no_tool)


async def _list_tools():
    return await management.list_tools(id=AGENT_ID, include_disabled=False, current_user=SimpleNamespace())


async def _tool_detail():
    return await management.get_tool_info(id=AGENT_ID, tool_identifier="id-mcp_bad_tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_list_tools, _tool_detail])
async def test_unbuildable_assigned_tool_reports_registry_unavailable(monkeypatch, read):
    """The registry build these routes used to go through answered 503 for the same row."""
    _wire_agent(monkeypatch)
    _wire_rows(
        monkeypatch,
        [_row("mcp_bad_tool", configuration=UNBUILDABLE_MCP_CONFIGURATION, source=MCP_SERVER_TOOL_SOURCE)],
    )

    with pytest.raises(AgentRegistryUnavailable) as raised:
        await read()

    assert "could not build" in str(raised.value)
    assert (raised.value.operation, raised.value.agent_id) == ("get_agent_by_id", AGENT_ID)
    assert "require_approval must be a boolean" in str(raised.value.__cause__)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_list_tools, _tool_detail])
async def test_database_failure_on_the_tool_lease_reports_registry_unavailable(monkeypatch, read):
    _wire_agent(monkeypatch)
    failure = OperationalError("SELECT", {}, Exception("connection reset"))
    _wire_rows(monkeypatch, [], failure=failure)

    with pytest.raises(AgentRegistryUnavailable) as raised:
        await read()

    assert "could not load" in str(raised.value)
    assert raised.value.__cause__ is failure


@pytest.mark.asyncio
async def test_sub_agent_tool_reads_share_the_wrapped_lease_and_keep_their_own_404(monkeypatch):
    _wire_agent(monkeypatch)
    failure = OperationalError("SELECT", {}, Exception("connection reset"))

    class _Session:
        def __init__(self, child_lookup):
            self.child_lookup = child_lookup

        async def connection(self, **_kwargs):
            return self

        async def scalar(self, *_args, **_kwargs):
            return self.child_lookup()

    def lease_with(child_lookup):
        @asynccontextmanager
        async def async_session_factory():
            yield _Session(child_lookup)

        async def get_database():
            return SimpleNamespace(async_session_factory=async_session_factory)

        monkeypatch.setattr(management, "get_database", get_database)

    def dropped():
        raise failure

    lease_with(dropped)
    with pytest.raises(AgentRegistryUnavailable):
        await management._read_tool_catalogs(AGENT_ID, include_resource_graph=False, child_id="child-1")

    lease_with(lambda: None)
    with pytest.raises(HTTPException) as raised:
        await management._read_tool_catalogs(AGENT_ID, include_resource_graph=False, child_id="child-1")
    assert raised.value.status_code == 404

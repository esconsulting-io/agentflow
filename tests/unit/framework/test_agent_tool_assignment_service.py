"""Tests for the canonical active agent-tool assignment reader."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from framework.services.agent_relationship_authority_service import (
    InactiveSubAgentRelationshipError,
    get_active_sub_agent_child_ids,
    get_active_sub_agent_relationships,
    require_active_sub_agent_relationships,
)
from framework.services.agent_tool_assignment_service import (
    AgentToolAuthorityError,
    get_active_agent_tool_assignments,
    require_active_agent_tool_assignments,
    require_active_agent_tools,
)

pytestmark = pytest.mark.unit


class _Result:
    """Result whose rows are only readable while the owning session is open.

    Real asyncpg results are pre-buffered, so a read after the session scope
    exits happens to work in production — this fake makes that ordering bug
    fail loudly so both authority readers must materialize rows in-scope.
    """

    def __init__(self, rows, session):
        self._rows = rows
        self._session = session

    def fetchall(self):
        if self._session.closed:
            raise AssertionError("rows must be materialized inside the session scope, not after it closes")
        return self._rows


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []
        self.closed = False

    async def __aenter__(self):
        self.closed = False
        return self

    async def __aexit__(self, exc_type, exc, tb):
        self.closed = True
        return False

    async def execute(self, statement, params):
        self.calls.append((str(statement), params))
        return _Result(self.rows, self)


class _Database:
    def __init__(self, rows):
        self.session = _Session(rows)

    def async_session_factory(self):
        return self.session


def _row(agent_id: str, agent_name: str, tool_name: str | None, *, config: dict | None = None):
    return SimpleNamespace(
        agent_id=agent_id,
        agent_name=agent_name,
        agent_updated_at="agent-v1",
        tool_id=f"{tool_name}-id" if tool_name is not None else None,
        tool_name=tool_name,
        assignment_config={} if tool_name is not None else None,
        catalog_config=config if tool_name is not None else None,
        tool_contract={"source": "system", "function_code": None},
    )


@pytest.mark.asyncio
async def test_reader_batches_active_assignments_and_keeps_zero_tool_agents() -> None:
    db = _Database(
        [
            SimpleNamespace(
                agent_id="agent-a",
                agent_name="AgentA",
                agent_updated_at="agent-v1",
                tool_id="tool-a",
                tool_name="alpha",
                assignment_config={},
                catalog_config={},
                tool_contract={"source": "system", "function_code": None},
            ),
            SimpleNamespace(
                agent_id="agent-a",
                agent_name="AgentA",
                agent_updated_at="agent-v1",
                tool_id="tool-z",
                tool_name="zulu",
                assignment_config={},
                catalog_config={},
                tool_contract={"source": "system", "function_code": None},
            ),
            SimpleNamespace(
                agent_id="agent-b",
                agent_name="AgentB",
                agent_updated_at="agent-v1",
                tool_id=None,
                tool_name=None,
                assignment_config=None,
                catalog_config=None,
                tool_contract={"source": "system", "function_code": None},
            ),
        ]
    )

    snapshots = await get_active_agent_tool_assignments(db, ["agent-a", "agent-b"])

    assert snapshots["agent-a"].tool_names == ("alpha", "zulu")
    assert snapshots["agent-a"].tool_ids == ("tool-a", "tool-z")
    assert snapshots["agent-a"].tool_count == 2
    assert snapshots["agent-b"].tool_names == ()
    assert snapshots["agent-b"].tool_count == 0
    assert snapshots["agent-a"].agent_updated_at == "agent-v1"
    assert len(db.session.calls) == 1
    sql, params = db.session.calls[0]
    assert "a.is_active = true" in sql
    assert "at.is_active = true" in sql
    assert "(t.available = true AND t.archived_at IS NULL)" in sql
    assert params == {"agent_ids": ["agent-a", "agent-b"]}


@pytest.mark.asyncio
async def test_reader_empty_filter_avoids_database_query() -> None:
    db = _Database([])

    assert await get_active_agent_tool_assignments(db, []) == {}
    assert db.session.calls == []


@pytest.mark.parametrize("status", ["active", "unavailable", "needs_review"])
async def test_mcp_catalog_status_controls_hydration_and_dispatch_authority(status):
    agent_id = str(uuid4())
    row = _row(
        agent_id,
        "MainAgent",
        "mcp_qa_lookup",
        config={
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
    row.tool_id = str(uuid4())
    row.tool_contract["source"] = "mcp_server"
    db = _Database([row])
    snapshot = (await get_active_agent_tool_assignments(db, [agent_id]))[agent_id]
    assert snapshot.tool_names == ((row.tool_name,) if status == "active" else ())
    if status == "active":
        await require_active_agent_tools(db, agent_id, [row.tool_name])
    else:
        with pytest.raises(AgentToolAuthorityError, match=row.tool_name):
            await require_active_agent_tools(db, agent_id, [row.tool_name])


@pytest.mark.asyncio
async def test_child_id_reader_preserves_relationship_only_filter_contract() -> None:
    db = _Database([("child-a",), ("child-b",)])

    child_ids = await get_active_sub_agent_child_ids(db)

    assert child_ids == {"child-a", "child-b"}
    assert len(db.session.calls) == 1
    sql, params = db.session.calls[0]
    assert "SELECT DISTINCT rel.child_id" in sql
    assert "rel.is_active = true" in sql
    assert "JOIN agents" not in sql
    assert params == {}


@pytest.mark.asyncio
async def test_reader_rejects_falsey_non_object_catalog_configuration() -> None:
    db = _Database([_row("agent-a", "AgentA", "alpha", config=[])])

    with pytest.raises(ValueError, match="tools.configuration.*object or null"):
        await get_active_agent_tool_assignments(db, ["agent-a"])


def test_required_snapshot_fails_loudly_when_live_agent_is_missing() -> None:
    with pytest.raises(RuntimeError, match="snapshot missing for agent 'agent-a'"):
        require_active_agent_tool_assignments({}, "agent-a")


@pytest.mark.asyncio
async def test_dispatch_authority_requires_every_requested_tool_to_remain_active() -> None:
    db = _Database([_row("agent-a", "AgentA", "still_active", config={})])

    await require_active_agent_tools(db, "agent-a", ["still_active"])

    with pytest.raises(AgentToolAuthorityError, match="disabled_during_turn"):
        await require_active_agent_tools(db, "agent-a", ["still_active", "disabled_during_turn"])


@pytest.mark.asyncio
async def test_dispatch_authority_rejects_changed_approval_policy() -> None:
    original_db = _Database([_row("agent-a", "AgentA", "send_email", config={"require_approval": False})])
    original = (await get_active_agent_tool_assignments(original_db, ["agent-a"]))["agent-a"]
    changed_db = _Database([_row("agent-a", "AgentA", "send_email", config={"require_approval": True})])

    with pytest.raises(AgentToolAuthorityError, match="send_email"):
        await require_active_agent_tools(
            changed_db,
            "agent-a",
            ["send_email"],
            dict(original.tool_fingerprints),
        )


@pytest.mark.asyncio
async def test_sub_agent_authority_rejects_changed_child_approval_policy() -> None:
    original_db = _Database([("parent", "child", "Child", {"require_approval": False}, "v1", {})])
    original = (await get_active_sub_agent_relationships(original_db, ["parent"]))["parent"]
    changed_db = _Database([("parent", "child", "Child", {"require_approval": True}, "v1", {})])

    with pytest.raises(InactiveSubAgentRelationshipError, match="child"):
        await require_active_sub_agent_relationships(
            changed_db,
            "parent",
            ["child"],
            {relationship.child_id: relationship.fingerprint for relationship in original},
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("assignment_config", {"require_approval": True}),
        ("catalog_config", {"mcp": {"tool_digest": "changed"}}),
        ("catalog_config", {"mcp": {"catalog_status": "needs_review"}}),
        ("catalog_config", {"mcp": {"credential_scope_policy": "tenant_required"}}),
        ("catalog_config", {"extension_policy": {"allowed": False}}),
        ("tool_contract", {"id": "replacement"}),
        ("tool_contract", {"source": "custom"}),
        ("tool_contract", {"description": "Changed callable description"}),
        ("tool_contract", {"function_code": "return 'changed'"}),
        ("tool_contract", {"created_by_user_id": "different-owner"}),
    ],
)
async def test_dispatch_authority_rejects_contract_changes_without_timestamp_change(field, value) -> None:
    row = _row("agent-a", "AgentA", "mcp_sales", config={})
    db = _Database([row])
    original = (await get_active_agent_tool_assignments(db, ["agent-a"]))["agent-a"]
    setattr(row, field, value)

    with pytest.raises(AgentToolAuthorityError, match="mcp_sales"):
        await require_active_agent_tools(db, "agent-a", ["mcp_sales"], dict(original.tool_fingerprints))

"""Integration contract for the ``/memories`` routes on a disposable tenant database.

Requests go through the production ``ApiError`` handler, memory router and service; only the personal-scope
dependency is replaced, by the unpartitioned context it resolves to when runtime scope partitioning is off. Every
expected failure is the standard ``{"code", "message", "details"}`` body, and every timestamp is ISO 8601 UTC ending
in ``Z``, the same string the ``recall_memory`` tool emits and ``expected_updated_at`` accepts.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime, timezone
import json
import re
from typing import Any

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
import pytest
import pytest_asyncio

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import memory
from agentflow_core.app.endpoints.personal_scope import PersonalResourceContext, get_personal_resource_context
from agentflow_core.bundled.tools.memory.memory_tools import recall_memory, save_memory
from agentflow_core.context.tool_context import clear_context
from agentflow_core.database.connection import tenant_context
from agentflow_core.memory.store import MemoryStore
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.memory_wiki_harness import Tenant, tool_error, tool_result

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

UTC_Z = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$"


@pytest_asyncio.fixture(loop_scope="module")
async def memory_routes_client(tenant: Tenant) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(memory.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    principal = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)
    app.dependency_overrides[get_personal_resource_context] = lambda: PersonalResourceContext(
        principal=principal, scope_partition_key=None
    )
    async with (
        tenant_context(tenant.name),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http,
    ):
        # The request context the authentication middleware binds for this caller.
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            yield http
        finally:
            clear_context()


def _api_error(response: Response, status_code: int, code: str) -> dict[str, Any] | None:
    assert response.status_code == status_code, response.text
    body = response.json()
    assert set(body) == {"code", "message", "details", "request_id", "detail"}, body
    assert body["request_id"] == response.headers["x-request-id"]
    assert body["code"] == code
    assert isinstance(body["message"], str) and body["message"]
    return body["details"]


async def _stored(tenant: Tenant, memory_id: str) -> dict[str, Any] | None:
    rows = await tenant.sql(
        "SELECT content, kind, valid_until, updated_at FROM memories WHERE id = CAST(:id AS uuid)", {"id": memory_id}
    )
    return rows[0] if rows else None


async def test_create_returns_utc_z_timestamps_and_resolves_duplicates_with_200(
    tenant: Tenant, memory_routes_client: AsyncClient
) -> None:
    """Fails when timestamps lack the ``Z`` UTC marker or name another instant than the row stores, when an identical
    create is 201 or adds a row, or when an agent-scope create is accepted."""
    created = await memory_routes_client.post(
        "/api/v1/memories",
        json={"content": "Board review on Friday.", "kind": "archival", "valid_until": "2099-01-01T09:00:00-05:00"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    for field in ("created_at", "updated_at", "valid_until"):
        assert body[field] is not None
        assert re.fullmatch(UTC_Z, body[field]), body
    assert body["valid_until"] == "2099-01-01T14:00:00Z"
    stored = await _stored(tenant, body["id"])
    assert stored is not None
    assert datetime.fromisoformat(body["updated_at"]) == stored["updated_at"]

    again = await memory_routes_client.post(
        "/api/v1/memories",
        json={"content": "Board review on Friday.", "kind": "archival", "valid_until": "2099-01-01T14:00:00Z"},
    )
    assert again.status_code == 200, again.text
    assert again.json() == body
    assert len(await tenant.sql("SELECT id FROM memories WHERE owner_user_id = :o", {"o": tenant.user_id})) == 1

    agent_scope = await memory_routes_client.post(
        "/api/v1/memories", json={"content": "x", "scope": "agent", "agent_id": "a1"}
    )
    assert agent_scope.status_code == 422


async def test_edit_takes_back_the_read_updated_at_and_reports_conflict_and_invalid_input(
    tenant: Tenant, memory_routes_client: AsyncClient
) -> None:
    """Fails when the ``updated_at`` a read returned is not accepted as ``expected_updated_at``, when any other
    spelling of it is accepted, when a stale version is not 409 ``memory_conflict``, or when rewriting a core memory
    into another one's content is not 422 ``memory_invalid``; no refused edit may write."""
    other = await tenant.seed_memory("User prefers metric units.", kind="core")
    target = await tenant.seed_memory("User prefers dark mode.", kind="core")
    read = (await memory_routes_client.get(f"/api/v1/memories/{target}")).json()
    token = read["updated_at"]

    naive = token.removesuffix("Z")
    offset = naive + "+00:00"
    for spelled in (naive, offset, "yesterday"):
        refused = await memory_routes_client.patch(
            f"/api/v1/memories/{target}", json={"content": "User prefers light mode.", "expected_updated_at": spelled}
        )
        assert refused.status_code == 422, (spelled, refused.text)
    assert (await _stored(tenant, target))["content"] == "User prefers dark mode."

    duplicate = await memory_routes_client.patch(
        f"/api/v1/memories/{target}", json={"content": "User prefers metric units.", "expected_updated_at": token}
    )
    assert _api_error(duplicate, 422, "memory_invalid") is None
    assert other in duplicate.json()["message"]
    assert (await _stored(tenant, target))["content"] == "User prefers dark mode."

    edited = await memory_routes_client.patch(
        f"/api/v1/memories/{target}", json={"content": "User prefers light mode.", "expected_updated_at": token}
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["content"] == "User prefers light mode."
    assert edited.json()["updated_at"] != token

    stale = await memory_routes_client.patch(
        f"/api/v1/memories/{target}", json={"content": "User prefers sepia mode.", "expected_updated_at": token}
    )
    assert _api_error(stale, 409, "memory_conflict") == {"memory_id": target}
    assert (await _stored(tenant, target))["content"] == "User prefers light mode."


async def test_missing_rows_are_memory_not_found_and_delete_is_204(
    tenant: Tenant, memory_routes_client: AsyncClient
) -> None:
    """Fails when delete answers with anything but an empty 204, leaves the row, or when a read, edit or delete of a
    missing or foreign memory is not 404 ``memory_not_found``."""
    memory_id = await tenant.seed_memory("Acme renewal closes on September 30.")
    foreign = await tenant.seed_memory("Foreign fact.", owner=tenant.other_user_id)
    token = (await memory_routes_client.get(f"/api/v1/memories/{memory_id}")).json()["updated_at"]

    deleted = await memory_routes_client.delete(f"/api/v1/memories/{memory_id}")
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert await _stored(tenant, memory_id) is None

    for response in (
        await memory_routes_client.get(f"/api/v1/memories/{memory_id}"),
        await memory_routes_client.delete(f"/api/v1/memories/{memory_id}"),
        await memory_routes_client.patch(
            f"/api/v1/memories/{memory_id}", json={"content": "x", "expected_updated_at": token}
        ),
        await memory_routes_client.delete(f"/api/v1/memories/{foreign}"),
    ):
        details = _api_error(response, 404, "memory_not_found")
        assert details is not None and details["memory_id"] in {memory_id, foreign}
    assert await _stored(tenant, foreign) is not None


async def test_list_shows_expired_archival_rows_with_their_expiry(
    tenant: Tenant, memory_routes_client: AsyncClient
) -> None:
    """Fails when an expired archival memory is hidden from the list or count (so it cannot be deleted), or listed
    without its ``Z`` expiry, or when an agent listing without ``agent_id`` is not 422 ``memory_invalid``."""
    expired = await tenant.seed_memory("Offsite in Lisbon last spring.")
    await tenant.sql(
        "UPDATE memories SET valid_until = TIMESTAMP '2020-03-01 12:00:00' WHERE id = CAST(:id AS uuid)",
        {"id": expired},
    )
    listed = await memory_routes_client.get("/api/v1/memories", params={"scope": "all"})
    assert listed.status_code == 200, listed.text
    [row] = [entry for entry in listed.json()["memories"] if entry["id"] == expired]
    assert row["valid_until"] == "2020-03-01T12:00:00Z"
    assert listed.json()["total"] == 1

    _api_error(await memory_routes_client.get("/api/v1/memories", params={"scope": "agent"}), 422, "memory_invalid")


async def test_recall_memory_emits_the_route_format_and_save_memory_takes_it_back(
    tenant: Tenant, memory_routes_client: AsyncClient
) -> None:
    """Fails when ``recall_memory`` reports ``updated_at`` in a different format than the routes, or when a
    ``save_memory`` correction refuses that string or accepts the naive spelling."""
    memory_id = await tenant.seed_memory("Project BLUEHERON launches in Rotterdam.")
    route_token = (await memory_routes_client.get(f"/api/v1/memories/{memory_id}")).json()["updated_at"]

    recalled = json.loads(tool_result(await tenant.run(recall_memory, {"query": "BLUEHERON Rotterdam"})))
    [item] = [entry for entry in recalled["memories"] if entry["id"] == memory_id]
    assert item["updated_at"] == route_token

    naive = tool_error(
        await tenant.run(
            save_memory,
            {
                "content": "Project BLUEHERON launches in Antwerp.",
                "memory_id": memory_id,
                "expected_updated_at": route_token.removesuffix("Z"),
            },
        )
    )
    assert "expected_updated_at" in json.dumps(naive)
    assert (await _stored(tenant, memory_id))["content"] == "Project BLUEHERON launches in Rotterdam."

    corrected = tool_result(
        await tenant.run(
            save_memory,
            {
                "content": "Project BLUEHERON launches in Antwerp.",
                "memory_id": memory_id,
                "expected_updated_at": item["updated_at"],
            },
        )
    )
    assert corrected == f"Memory saved. id={memory_id}\nContent: Project BLUEHERON launches in Antwerp."
    assert (await _stored(tenant, memory_id))["content"] == "Project BLUEHERON launches in Antwerp."


async def test_memory_cursor_preserves_order_deleted_anchor_and_personal_visibility(
    tenant: Tenant, memory_routes_client: AsyncClient
):
    from uuid import uuid4

    stamp = datetime(2026, 11, 29, 12, tzinfo=timezone.utc)
    agent = str(uuid4())
    ids = []
    for kind, scope in (("core", "user"), ("core", "agent"), ("archival", "user"), ("archival", "agent")):
        for number in range(2):
            ids.append(
                await tenant.seed_memory(
                    f"Cursor evidence {kind} {scope} {number}",
                    kind=kind,
                    scope=scope,
                    agent_id=agent if scope == "agent" else None,
                    updated_at=stamp,
                )
            )
    foreign = await tenant.seed_memory("Other owner cursor evidence", owner=tenant.other_user_id)
    partitioned = await tenant.seed_memory("Other partition cursor evidence", partition="separate-partition")
    legacy = (await memory_routes_client.get("/api/v1/memories", params={"scope": "all", "limit": 200})).json()
    expected = [row["id"] for row in legacy["memories"]]
    assert set(expected) == set(ids)
    assert foreign not in expected and partitioned not in expected
    first = (await memory_routes_client.get("/api/v1/memories", params={"scope": "all", "limit": 3})).json()
    assert [row["id"] for row in first["memories"]] == expected[:3]
    cursor = first["next_cursor"]
    assert isinstance(cursor, str)
    assert (await memory_routes_client.delete("/api/v1/memories/" + expected[2])).status_code == 204
    await tenant.seed_memory(
        "A concurrent new head", kind="core", updated_at=datetime(2026, 11, 30, tzinfo=timezone.utc)
    )
    for params in (
        {"scope": "user", "after": cursor},
        {"scope": "all", "kind": "core", "after": cursor},
        {"scope": "all", "after": cursor + "="},
    ):
        rejected = await memory_routes_client.get("/api/v1/memories", params=params)
        _api_error(rejected, 422, "memory_invalid")
    transport = memory_routes_client._transport
    assert isinstance(transport, ASGITransport)
    app = transport.app
    assert isinstance(app, FastAPI)
    original_context = app.dependency_overrides[get_personal_resource_context]
    try:
        for owner, partition, visible in (
            (tenant.other_user_id, None, foreign),
            (tenant.user_id, "separate-partition", partitioned),
        ):
            principal = authenticated_principal_fixture(user_id=owner, tenant_name=tenant.name)

            def context_dependency(context):
                return lambda: context

            app.dependency_overrides[get_personal_resource_context] = context_dependency(
                PersonalResourceContext(principal=principal, scope_partition_key=partition)
            )
            denied = await memory_routes_client.get("/api/v1/memories", params={"scope": "all", "after": cursor})
            _api_error(denied, 422, "memory_invalid")
            allowed = await memory_routes_client.get("/api/v1/memories", params={"scope": "all"})
            assert [row["id"] for row in allowed.json()["memories"]] == [visible]
    finally:
        app.dependency_overrides[get_personal_resource_context] = original_context
    remaining = []
    while cursor is not None:
        response = await memory_routes_client.get(
            "/api/v1/memories", params={"scope": "all", "limit": 2, "after": cursor}
        )
        assert response.status_code == 200, response.text
        page = response.json()
        remaining.extend(row["id"] for row in page["memories"])
        cursor = page["next_cursor"]
    assert remaining == expected[3:]
    # Offsets are retired: a memory_routes_client still skipping rows gets a validation error, not page one again.
    skipped = await memory_routes_client.get("/api/v1/memories", params={"scope": "all", "offset": 1, "limit": 2})
    assert skipped.status_code == 422, skipped.text


async def test_memory_cursor_seek_avoids_deep_offset_scan_with_matching_index(tenant: Tenant):
    from sqlalchemy import event

    from agentflow_core.database.connection import get_database
    from agentflow_core.memory.listing import MemoryListPosition

    await tenant.sql(
        """
        INSERT INTO memories(owner_user_id,scope,kind,content,created_at,updated_at)
        SELECT :owner,'user','archival','Cursor plan fixture '||n,
               timestamp '2026-11-29 12:00:00',timestamp '2026-11-29 12:00:00'-n*interval '1 second'
        FROM generate_series(1,2000) n
    """,
        {"owner": tenant.user_id},
    )
    [anchor] = await tenant.sql(
        """
        SELECT id::text AS id,updated_at FROM memories WHERE owner_user_id=:owner
        ORDER BY updated_at DESC,id DESC OFFSET 1900 LIMIT 1
    """,
        {"owner": tenant.user_id},
    )
    async with tenant_context(tenant.name):
        db = await get_database()
    assert db.engine is not None
    captured = []

    def capture(_conn, _cursor, statement, parameters, _context, _many):
        if statement.startswith("SELECT memories."):
            captured.append((statement, parameters))

    event.listen(db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        rows = await MemoryStore(db).list_memories(
            tenant.user_id,
            limit=20,
            after=MemoryListPosition(
                "archival",
                "user",
                anchor["updated_at"],
                anchor["id"],
            ),
        )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", capture)
    assert len(rows) == 20
    assert len(captured) == 1
    statement, parameters = captured[0]

    async def explain():
        async with db.async_session_factory() as session:
            connection = await session.connection()
            value = (
                await connection.exec_driver_sql("EXPLAIN(ANALYZE,BUFFERS,FORMAT JSON) " + statement, parameters)
            ).scalar_one()
        return (json.loads(value) if isinstance(value, str) else value)[0]["Plan"]

    # Only the disposable fixture is altered; exercise the actual concurrent
    # migration in both directions and verify that it leaves source rows intact.
    assert tenant.name.startswith("processing-test-")

    async def migrate(direction):
        from importlib import import_module

        from alembic.migration import MigrationContext
        from alembic.operations import Operations

        revision = import_module("agentflow_core.migrations.versions.0429_memory_management_cursor")

        def apply(connection):
            with Operations.context(MigrationContext.configure(connection)):
                getattr(revision, direction)()

        async with db.engine.connect() as connection:
            await connection.run_sync(apply)

    async def row_digest():
        [row] = await tenant.sql(
            "SELECT md5(string_agg(row_to_json(m)::text, '' ORDER BY id)) AS digest FROM memories m"
        )
        return row["digest"]

    original_digest = await row_digest()
    await migrate("downgrade")
    before = await explain()
    await migrate("upgrade")
    assert await row_digest() == original_digest
    await tenant.sql("ANALYZE memories")
    after = await explain()

    def nodes(plan):
        yield plan
        for child in plan.get("Plans", []):
            yield from nodes(child)

    def scanned(plan):
        return max(
            node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
            for node in nodes(plan)
            if "Scan" in node["Node Type"]
        )

    assert any(node.get("Index Name") == "idx_memories_management_cursor" for node in nodes(after)), after
    assert scanned(before) >= 1900, before
    # PostgreSQL may cheaply bitmap/sort the final 99 candidates rather than
    # fetch 20 heap rows in index order. Neither plan should traverse the old prefix.
    assert scanned(after) <= 100, after
    print({"memory_cursor_plan": {"before_scanned": scanned(before), "after_scanned": scanned(after)}})


async def test_manual_content_edit_clears_source_and_inaccessible_sources_are_hidden(
    tenant: Tenant, memory_routes_client: AsyncClient
):
    source = await tenant.create_conversation()
    foreign = await tenant.create_conversation(user_id=tenant.other_user_id)
    tool_result(await tenant.run(save_memory, {"content": "User prefers metric units."}, conversation_id=source))
    rows = (await memory_routes_client.get("/api/v1/memories", params={"scope": "all"})).json()["memories"]
    assert len(rows) == 1
    row = rows[0]
    assert row["source_conversation_id"] == source
    unchanged = await memory_routes_client.patch(
        f"/api/v1/memories/{row['id']}", json={"expected_updated_at": row["updated_at"], "content": row["content"]}
    )
    assert unchanged.status_code == 200, unchanged.text
    assert unchanged.json()["source_conversation_id"] == source
    row = unchanged.json()
    response = await memory_routes_client.patch(
        f"/api/v1/memories/{row['id']}",
        json={"expected_updated_at": row["updated_at"], "content": "User prefers imperial units."},
    )
    assert response.status_code == 200, response.text
    assert response.json()["source_conversation_id"] is None
    await tenant.sql(
        "UPDATE memories SET source_conversation_id = :source WHERE id = CAST(:id AS uuid)",
        {"source": foreign, "id": row["id"]},
    )
    assert (await memory_routes_client.get(f"/api/v1/memories/{row['id']}")).json()["source_conversation_id"] is None

"""Integration contract for the ``/wiki`` routes on a disposable tenant database.

Requests go through the production ``ApiError`` handler, wiki router, scope resolution and service; only the
authenticated caller is replaced (``wiki_caller``), and runtime scope partitioning is off unless a test turns it on.
Every expected failure must be the standard ``{"code", "message", "details", "request_id"}`` body, and every invalid
input a 422.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
import pytest
import pytest_asyncio

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import personal_scope, wiki
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import tenant_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.tools.memory_wiki_harness import Tenant

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]


@pytest.fixture
def wiki_caller(tenant: Tenant, monkeypatch: pytest.MonkeyPatch) -> dict[str, AuthenticatedPrincipal]:
    """The authenticated caller of every request; a test may replace ``wiki_caller["principal"]``."""
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", False)
    return {"principal": authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)}


@pytest_asyncio.fixture(loop_scope="module")
async def wiki_routes_client(
    tenant: Tenant, wiki_caller: dict[str, AuthenticatedPrincipal]
) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(wiki.router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: wiki_caller["principal"]
    async with (
        tenant_context(tenant.name),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http,
    ):
        yield http


def _api_error(response: Response, status_code: int, code: str) -> dict[str, Any] | None:
    assert response.status_code == status_code, response.text
    body = response.json()
    assert set(body) == {"code", "message", "details", "request_id", "detail"}, body
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert body["code"] == code
    assert isinstance(body["message"], str) and body["message"]
    return body["details"]


async def _save(
    wiki_routes_client: AsyncClient, path: str, content: str, expected_updated_at: str | None = None
) -> Response:
    body: dict[str, Any] = {"path": path, "content": content}
    if expected_updated_at is not None:
        body["expected_updated_at"] = expected_updated_at
    return await wiki_routes_client.put("/api/v1/wiki/page", json=body)


async def _move(
    wiki_routes_client: AsyncClient, source_path: str, destination_path: str, expected_updated_at: str
) -> Response:
    return await wiki_routes_client.post(
        "/api/v1/wiki/page/move",
        json={
            "source_path": source_path,
            "destination_path": destination_path,
            "expected_updated_at": expected_updated_at,
        },
    )


async def test_creating_a_page_at_an_occupied_path_is_wiki_page_exists(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when a create (no expected_updated_at) at a path that already holds a page is reported as a stale-version
    conflict instead of ``wiki_page_exists``, or when it changes the live page."""
    await tenant.seed_page("notes/plan.md", "# Plan\nOriginal")
    live = await tenant.page("notes/plan.md")

    response = await _save(wiki_routes_client, "notes/plan.md", "# Plan\nNew")

    assert _api_error(response, 409, "wiki_page_exists") == {"path": "notes/plan.md", "operation": "save"}
    assert await tenant.page("notes/plan.md") == live


async def test_save_creates_then_replaces_and_rejects_stale_and_vanished_versions(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when a create or a CAS replace does not persist, when a replace carrying an outdated expected_updated_at
    is not ``wiki_page_conflict`` or changes the page, or when a replace of a page deleted meanwhile is not
    ``wiki_page_not_found``."""
    created = await _save(wiki_routes_client, "notes/plan.md", "# Plan\nOriginal")
    assert created.status_code == 200, created.text
    original_token = created.json()["updated_at"]

    replaced = await _save(wiki_routes_client, "notes/plan.md", "# Plan\nRewritten", original_token)
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["content"] == "# Plan\nRewritten"
    live = await tenant.page("notes/plan.md")

    stale = await _save(wiki_routes_client, "notes/plan.md", "# Plan\nStale", original_token)
    assert _api_error(stale, 409, "wiki_page_conflict") == {"path": "notes/plan.md", "operation": "save"}
    assert await tenant.page("notes/plan.md") == live

    await tenant.sql("DELETE FROM wiki_pages WHERE owner_user_id = :owner RETURNING path", {"owner": tenant.user_id})
    vanished = await _save(wiki_routes_client, "notes/plan.md", "# Plan\nLate", replaced.json()["updated_at"])
    assert _api_error(vanished, 404, "wiki_page_not_found") == {"path": "notes/plan.md", "operation": "save"}
    assert await tenant.page("notes/plan.md") is None


async def test_invalid_input_is_422_before_any_write(tenant: Tenant, wiki_routes_client: AsyncClient) -> None:
    """Fails when malformed paths, timestamps, unknown fields, directories, queries or limits are accepted, reach
    storage, or are rejected with any status but 422."""
    responses = [
        await _save(wiki_routes_client, "/abs.md", "x"),
        await _save(wiki_routes_client, "notes/a.md", "x", "yesterday"),
        await wiki_routes_client.put(
            "/api/v1/wiki/page", json={"path": "notes/a.md", "content": "x", "owner": "someone"}
        ),
        await _move(wiki_routes_client, "notes/a.md", "../b.md", "2026-01-01T00:00:00"),
        await wiki_routes_client.get("/api/v1/wiki/tree", params={"limit": 0}),
        await wiki_routes_client.get("/api/v1/wiki/tree", params={"limit": wiki.MAX_WIKI_API_LIST_LIMIT + 1}),
        await wiki_routes_client.get("/api/v1/wiki/tree", params={"directory": "projects/"}),
        await wiki_routes_client.get("/api/v1/wiki/tree", params={"cursor": ""}),
        await wiki_routes_client.get("/api/v1/wiki/search", params={"query": " padded "}),
    ]
    assert [response.status_code for response in responses] == [422] * len(responses)
    assert await tenant.sql("SELECT path FROM wiki_pages WHERE owner_user_id = :owner", {"owner": tenant.user_id}) == []


async def test_read_is_owner_scoped_and_missing_pages_are_wiki_page_not_found(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when a page is readable by a user who does not own it, or when a missing page is not the standard 404."""
    await tenant.seed_page("notes/own.md", "# Mine")
    await tenant.seed_page("notes/theirs.md", "# Theirs", owner=tenant.other_user_id)

    own = await wiki_routes_client.get("/api/v1/wiki/page", params={"path": "notes/own.md"})
    assert own.status_code == 200, own.text
    assert own.json()["content"] == "# Mine"

    theirs = await wiki_routes_client.get("/api/v1/wiki/page", params={"path": "notes/theirs.md"})
    assert _api_error(theirs, 404, "wiki_page_not_found") == {"path": "notes/theirs.md", "operation": "read"}


async def test_delete_is_204_moves_the_page_to_trash_and_restores_from_it(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when a delete is not 204 with an empty body, when a stale or repeated delete is not the standard error,
    when the deleted page is missing from the trash, or when restoring into a taken path overwrites the live page."""
    seeded = await tenant.seed_page("notes/plan.md", "# Plan")
    token = seeded["updated_at"].isoformat()

    stale = await wiki_routes_client.delete(
        "/api/v1/wiki/page", params={"path": "notes/plan.md", "expected_updated_at": "2020-01-01T00:00:00"}
    )
    assert _api_error(stale, 409, "wiki_page_conflict") == {"path": "notes/plan.md", "operation": "delete"}

    deleted = await wiki_routes_client.delete(
        "/api/v1/wiki/page", params={"path": "notes/plan.md", "expected_updated_at": token}
    )
    assert deleted.status_code == 204, deleted.text
    assert deleted.content == b""
    assert await tenant.page("notes/plan.md") is None

    again = await wiki_routes_client.delete(
        "/api/v1/wiki/page", params={"path": "notes/plan.md", "expected_updated_at": token}
    )
    assert _api_error(again, 404, "wiki_page_not_found") == {"path": "notes/plan.md", "operation": "delete"}

    trash = await wiki_routes_client.get("/api/v1/wiki/trash")
    assert trash.status_code == 200, trash.text
    assert (trash.json()["has_more"], trash.json()["next_cursor"]) == (False, None)
    [entry] = trash.json()["entries"]
    assert (entry["path"], entry["op"]) == ("notes/plan.md", "deleted")

    recreated = await _save(wiki_routes_client, "notes/plan.md", "# Plan\nNew")
    assert recreated.status_code == 200, recreated.text
    occupied = await wiki_routes_client.post(f"/api/v1/wiki/versions/{entry['id']}/restore", json={})
    assert _api_error(occupied, 409, "wiki_page_exists") == {"path": "notes/plan.md", "operation": "restore"}
    assert (await tenant.page("notes/plan.md"))["content"] == "# Plan\nNew"

    restored = await wiki_routes_client.post(
        f"/api/v1/wiki/versions/{entry['id']}/restore",
        json={"expected_updated_at": recreated.json()["updated_at"]},
    )
    assert restored.status_code == 200, restored.text
    assert (await tenant.page("notes/plan.md"))["content"] == "# Plan"


async def test_unknown_versions_are_wiki_page_version_not_found(wiki_routes_client: AsyncClient) -> None:
    """Fails when reading or restoring a version that does not exist is not the standard 404 naming the version."""
    version_id = str(uuid.uuid4())

    read = await wiki_routes_client.get(f"/api/v1/wiki/versions/{version_id}")
    assert _api_error(read, 404, "wiki_page_version_not_found") == {"version_id": version_id}

    restore = await wiki_routes_client.post(
        f"/api/v1/wiki/versions/{version_id}/restore", json={"expected_updated_at": None}
    )
    assert _api_error(restore, 404, "wiki_page_version_not_found") == {"version_id": version_id}


async def test_move_reports_each_failure_with_its_standard_code(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when a move onto a taken path, with a stale token, of a missing page, or onto its own path is not reported
    with its standard code, when a failed move changes either page, or when a valid move does not carry the page."""
    source = await tenant.seed_page("notes/plan.md", "# Plan")
    await tenant.seed_page("archive/plan.md", "# Archived")
    token = source["updated_at"].isoformat()

    taken = await _move(wiki_routes_client, "notes/plan.md", "archive/plan.md", token)
    assert _api_error(taken, 409, "wiki_destination_exists") == {"path": "archive/plan.md", "operation": "move"}

    stale = await _move(wiki_routes_client, "notes/plan.md", "notes/renamed.md", "2020-01-01T00:00:00")
    assert _api_error(stale, 409, "wiki_page_conflict") == {"path": "notes/plan.md", "operation": "move"}

    missing = await _move(wiki_routes_client, "notes/missing.md", "notes/renamed.md", token)
    assert _api_error(missing, 404, "wiki_page_not_found") == {"path": "notes/missing.md", "operation": "move"}

    same = await _move(wiki_routes_client, "notes/plan.md", "notes/plan.md", token)
    assert _api_error(same, 422, "invalid_wiki_request") is None

    assert (await tenant.page("notes/plan.md"))["content"] == "# Plan"
    assert (await tenant.page("archive/plan.md"))["content"] == "# Archived"

    moved = await _move(wiki_routes_client, "notes/plan.md", "notes/renamed.md", token)
    assert moved.status_code == 200, moved.text
    assert moved.json()["path"] == "notes/renamed.md"
    assert await tenant.page("notes/plan.md") is None


async def test_tree_and_search_paginate_and_reject_cursors_from_another_listing(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when tree or search pages do not continue through ``next_cursor`` to a final page with a null cursor, or
    when a cursor issued for one listing is accepted by another instead of returning ``invalid_wiki_request``."""
    for name in ("alpha", "beta", "gamma"):
        await tenant.seed_page(f"notes/{name}.md", f"# {name}\nshared term")

    first = await wiki_routes_client.get("/api/v1/wiki/tree", params={"directory": "notes", "limit": 2})
    assert first.status_code == 200, first.text
    assert first.json()["has_more"] is True
    tree_cursor = first.json()["next_cursor"]
    second = await wiki_routes_client.get(
        "/api/v1/wiki/tree", params={"directory": "notes", "limit": 2, "cursor": tree_cursor}
    )
    assert second.status_code == 200, second.text
    assert (second.json()["has_more"], second.json()["next_cursor"]) == (False, None)
    paths = [entry["path"] for entry in first.json()["entries"] + second.json()["entries"]]
    assert paths == ["notes/alpha.md", "notes/beta.md", "notes/gamma.md"]

    search_first = await wiki_routes_client.get("/api/v1/wiki/search", params={"query": "shared term", "limit": 2})
    assert search_first.status_code == 200, search_first.text
    assert search_first.json()["has_more"] is True
    search_second = await wiki_routes_client.get(
        "/api/v1/wiki/search",
        params={"query": "shared term", "limit": 2, "cursor": search_first.json()["next_cursor"]},
    )
    assert search_second.status_code == 200, search_second.text
    assert (search_second.json()["has_more"], search_second.json()["next_cursor"]) == (False, None)
    matched = {match["path"] for match in search_first.json()["matches"] + search_second.json()["matches"]}
    assert matched == {"notes/alpha.md", "notes/beta.md", "notes/gamma.md"}

    cross_listing = await wiki_routes_client.get(
        "/api/v1/wiki/search", params={"query": "shared term", "cursor": tree_cursor}
    )
    _api_error(cross_listing, 422, "invalid_wiki_request")
    other_directory = await wiki_routes_client.get("/api/v1/wiki/tree", params={"limit": 2, "cursor": tree_cursor})
    _api_error(other_directory, 422, "invalid_wiki_request")


async def test_wiki_read_citation_preserves_revision_and_personal_scope(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """A real read handle opens the cited bytes after edits/deletion, never another scope or a replacement."""
    from datetime import timedelta

    import sqlalchemy as sa

    from agentflow_core.bundled.tools.wiki.wiki_tools import load_wiki
    from agentflow_core.database.connection import get_database
    from agentflow_core.database.migration_models import ConversationCitationHandle, WikiPageVersion
    from agentflow_core.execution.runtime_partition import PersonalScopePartition
    from agentflow_core.wiki.history_service import read_wiki_citation
    from tests.integration.tools.memory_wiki_harness import tool_result

    path = "citations/" + "🧭" * 485 + ".md"
    await tenant.seed_page(path, 'Original fact\n<cite ref="c999"/>')
    from types import SimpleNamespace

    original = SimpleNamespace(**await tenant.page(path))
    conversation = await tenant.create_conversation()
    rendered = tool_result(
        await tenant.run(load_wiki, {"action": "read", "path": original.path}, conversation_id=conversation)
    )
    assert rendered.startswith(f"**Citation handle:** c1\n\npath: {path}")
    db = await get_database()
    async with db.async_session_factory() as session:
        stored = await session.scalar(
            sa.select(ConversationCitationHandle.citation).where(
                ConversationCitationHandle.conversation_id == conversation,
            )
        )
    assert stored["type"] == "wiki"
    source = stored["locator"]

    async def read():
        return await wiki_routes_client.get("/api/v1/wiki/citation", params={"source": source})

    queries = []

    def count_read(_connection, _cursor, statement, _parameters, _context, _many):
        if "wiki_pages" in statement or "wiki_page_versions" in statement:
            queries.append(statement)

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", count_read)
    try:
        first = await read()
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", count_read)
    assert len(queries) == 1
    from agentflow_core.citations.handles import citation_from_json

    assert dict(citation_from_json(stored).attributes()) == {"url": source, "file": original.path}
    assert first.status_code == 200, first.text
    assert first.json()["content"] == original.content
    replacement = await _save(wiki_routes_client, original.path, "Corrected fact", original.updated_at.isoformat())
    assert replacement.status_code == 200, replacement.text
    assert (await read()).json()["content"] == original.content
    deleted = await wiki_routes_client.delete(
        "/api/v1/wiki/page",
        params={
            "path": original.path,
            "expected_updated_at": replacement.json()["updated_at"],
        },
    )
    assert deleted.status_code == 204, deleted.text
    assert (await read()).json()["content"] == original.content
    assert await read_wiki_citation(tenant.other_user_id, source, partition=PersonalScopePartition(None)) is None
    assert (
        await read_wiki_citation(tenant.user_id, source, partition=PersonalScopePartition("another-partition")) is None
    )
    tampered = source[:-1] + ("0" if source[-1] != "0" else "1")
    refused = await wiki_routes_client.get("/api/v1/wiki/citation", params={"source": tampered})
    assert refused.status_code == 404 and refused.json()["code"] == "wiki_citation_unavailable"
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.update(WikiPageVersion)
            .where(
                WikiPageVersion.owner_user_id == tenant.user_id,
                WikiPageVersion.path == original.path,
            )
            .values(recorded_at=sa.func.now() - timedelta(days=31))
        )
    expired = await read()
    assert expired.status_code == 404 and expired.json()["code"] == "wiki_citation_unavailable"
    invalid = await wiki_routes_client.get("/api/v1/wiki/citation", params={"source": "wiki://invalid"})
    assert invalid.status_code == 422 and invalid.json()["code"] == "invalid_wiki_request"


async def _team_rows(tenant: Tenant) -> list[dict[str, Any]]:
    return await tenant.sql(
        "SELECT path, content, author_kind, author_id FROM wiki_pages WHERE owner_kind = 'tenant' ORDER BY path"
    )


async def test_team_scope_needs_no_selected_scope_and_records_each_author(
    tenant: Tenant,
    wiki_routes_client: AsyncClient,
    wiki_caller: dict[str, AuthenticatedPrincipal],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when ``scope=team`` requires a selected personal scope, writes into the caller's personal wiki, is not
    readable by another member, or a version does not report the author of the content it keeps."""
    monkeypatch.setattr(personal_scope.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    monkeypatch.setattr(personal_scope, "get_scoped_personal_principal", lambda _request, current: _resolved(current))
    personal = await wiki_routes_client.get("/api/v1/wiki/tree")
    assert _api_error(personal, 403, "personal_scope_required") is None

    team = {"scope": "team"}
    created = await wiki_routes_client.put(
        "/api/v1/wiki/page", params=team, json={"path": "decisions/pricing.md", "content": "v1"}
    )
    assert created.status_code == 200, created.text
    assert await tenant.page("decisions/pricing.md") is None
    wiki_caller["principal"] = authenticated_principal_fixture(user_id=tenant.other_user_id, tenant_name=tenant.name)
    replaced = await wiki_routes_client.put(
        "/api/v1/wiki/page",
        params=team,
        json={"path": "decisions/pricing.md", "content": "v2", "expected_updated_at": created.json()["updated_at"]},
    )
    assert replaced.status_code == 200, replaced.text
    assert await _team_rows(tenant) == [
        {"path": "decisions/pricing.md", "content": "v2", "author_kind": "user", "author_id": tenant.other_user_id}
    ]

    versions = await wiki_routes_client.get(
        "/api/v1/wiki/page/versions", params={**team, "path": "decisions/pricing.md"}
    )
    assert versions.status_code == 200, versions.text
    [version] = versions.json()["entries"]
    assert (version["op"], version["author"]) == (
        "replaced",
        {"kind": "user", "id": tenant.user_id, "run_id": None, "display_name": None, "conversation_id": None},
    )

    found = await wiki_routes_client.get(
        "/api/v1/wiki/search", params={**team, "query": "v2 OR v1", "mode": "fulltext"}
    )
    assert found.status_code == 200, found.text
    assert [(m["path"], m["line_number"], m["snippet"]) for m in found.json()["matches"]] == [
        ("decisions/pricing.md", 1, "v2")
    ]


async def _resolved(principal: AuthenticatedPrincipal) -> AuthenticatedPrincipal:
    return principal


async def test_only_people_change_team_pages_over_the_api(
    tenant: Tenant, wiki_routes_client: AsyncClient, wiki_caller: dict[str, AuthenticatedPrincipal]
) -> None:
    """Fails when a non-human principal can save, move, delete or restore a team page over REST, or cannot read one."""
    team = {"scope": "team"}
    created = await wiki_routes_client.put(
        "/api/v1/wiki/page", params=team, json={"path": "runs/today.md", "content": "Run log"}
    )
    assert created.status_code == 200, created.text
    token = created.json()["updated_at"]
    wiki_caller["principal"] = authenticated_principal_fixture(
        user_id="team-wiki-service", principal_type="machine", tenant_name=tenant.name
    )

    attempts = [
        wiki_routes_client.put(
            "/api/v1/wiki/page",
            params=team,
            json={"path": "runs/today.md", "content": "Overwritten", "expected_updated_at": token},
        ),
        wiki_routes_client.post(
            "/api/v1/wiki/page/move",
            params=team,
            json={"source_path": "runs/today.md", "destination_path": "runs/moved.md", "expected_updated_at": token},
        ),
        wiki_routes_client.delete(
            "/api/v1/wiki/page", params={**team, "path": "runs/today.md", "expected_updated_at": token}
        ),
        wiki_routes_client.post(
            f"/api/v1/wiki/versions/{uuid.uuid4()}/restore", params=team, json={"expected_updated_at": None}
        ),
    ]
    for attempt in attempts:
        assert _api_error(await attempt, 403, "wiki_team_change_forbidden") is None
    assert await _team_rows(tenant) == [
        {"path": "runs/today.md", "content": "Run log", "author_kind": "user", "author_id": tenant.user_id}
    ]
    read = await wiki_routes_client.get("/api/v1/wiki/page", params={**team, "path": "runs/today.md"})
    assert (read.status_code, read.json()["content"]) == (200, "Run log")


async def test_version_authors_carry_names_and_run_conversations_in_a_constant_number_of_statements(
    tenant: Tenant, wiki_routes_client: AsyncClient
) -> None:
    """Fails when a team version's user author lacks its recorded display name, a run author lacks its
    conversation, either detail leaks onto the other author kind or invents a value for an unknown author, or when
    resolving them costs statements per listed version instead of a constant batch per page."""
    import sqlalchemy as sa

    from agentflow_core.database.connection import get_database

    team = {"scope": "team"}
    path = "decisions/authors.md"
    conversation_id = await tenant.create_conversation()
    await tenant.sql(
        "INSERT INTO conversation_runs (id, conversation_id, root_call_id, status) "
        "VALUES (:id, :conversation_id, :root_call_id, 'completed')",
        {"id": f"run-{uuid.uuid4()}", "conversation_id": conversation_id, "root_call_id": "wiki-author-root"},
    )
    await tenant.sql(
        "INSERT INTO principal_display_profiles (principal_id, scope_partition_key, display_name, source, observed_at) "
        "VALUES (:principal_id, :partition, 'Ada Lovelace', 'verified_auth', now()) "
        "ON CONFLICT (principal_id, scope_partition_key) DO UPDATE SET display_name = EXCLUDED.display_name",
        {"principal_id": tenant.user_id, "partition": "scope:v1:sha256:" + "0" * 64},
    )

    async def write_versions(count: int) -> None:
        live = await wiki_routes_client.get("/api/v1/wiki/page", params={**team, "path": path})
        token = live.json()["updated_at"] if live.status_code == 200 else None
        for _ in range(count):
            body: dict[str, Any] = {"path": path, "content": f"v{uuid.uuid4()}"}
            if token is not None:
                body["expected_updated_at"] = token
            saved = await wiki_routes_client.put("/api/v1/wiki/page", params=team, json=body)
            assert saved.status_code == 200, saved.text
            token = saved.json()["updated_at"]

    async def mark_run_authors(run_ids: list[str | None]) -> None:
        """Rewrite the oldest user-authored versions as service writes by ``run_ids`` (None: outside a run)."""
        for run_id in run_ids:
            await tenant.sql(
                "UPDATE wiki_page_versions SET author_kind = 'service', author_id = 'curator-service', "
                "author_run_id = :run_id WHERE id = (SELECT id FROM wiki_page_versions WHERE owner_kind = 'tenant' "
                "AND path = :path AND author_kind = 'user' ORDER BY recorded_at, id LIMIT 1)",
                {"run_id": run_id, "path": path},
            )

    async with tenant_context(tenant.name):
        engine = (await get_database()).engine.sync_engine
    statements: list[str] = []

    def count(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    async def list_versions() -> list[dict[str, Any]]:
        statements.clear()
        sa.event.listen(engine, "before_cursor_execute", count)
        try:
            response = await wiki_routes_client.get("/api/v1/wiki/page/versions", params={**team, "path": path})
        finally:
            sa.event.remove(engine, "before_cursor_execute", count)
        assert response.status_code == 200, response.text
        return [entry["author"] for entry in response.json()["entries"]]

    await write_versions(3)
    await mark_run_authors(["wiki-author-root"])
    small = await list_versions()
    small_statements = len(statements)
    assert small == [
        {"kind": "user", "id": tenant.user_id, "run_id": None, "display_name": "Ada Lovelace", "conversation_id": None},
        {
            "kind": "service",
            "id": "curator-service",
            "run_id": "wiki-author-root",
            "display_name": None,
            "conversation_id": conversation_id,
        },
    ]

    await write_versions(8)
    await mark_run_authors(["wiki-author-root", "wiki-author-gone", None])
    large = await list_versions()
    assert len(statements) == small_statements
    assert len(large) == 10
    assert (
        large[:6]
        == [
            {
                "kind": "user",
                "id": tenant.user_id,
                "run_id": None,
                "display_name": "Ada Lovelace",
                "conversation_id": None,
            }
        ]
        * 6
    )
    assert large[6:] == [
        {"kind": "service", "id": "curator-service", "run_id": None, "display_name": None, "conversation_id": None},
        {
            "kind": "service",
            "id": "curator-service",
            "run_id": "wiki-author-gone",
            "display_name": None,
            "conversation_id": None,
        },
        {
            "kind": "service",
            "id": "curator-service",
            "run_id": "wiki-author-root",
            "display_name": None,
            "conversation_id": conversation_id,
        },
        {
            "kind": "service",
            "id": "curator-service",
            "run_id": "wiki-author-root",
            "display_name": None,
            "conversation_id": conversation_id,
        },
    ]

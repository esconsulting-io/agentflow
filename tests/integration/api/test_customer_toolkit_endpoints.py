"""Integration tests for the customer toolkit endpoints + adjacent tool
endpoints (unassign/delete/create individual tools).

Exercises the real FastAPI surface against a real tenant Postgres. S3 uploads
are stubbed in-process so CI does not need AWS credentials. Tests are skipped
when ``DATABASE_URL`` is unset.

Coverage matrix:

1. Module-wide JSDoc syntax error -> 422, no partial rows, no S3 object.
2. Single tool with an invalid name within an otherwise valid module -> 422
   and atomic rollback (no ``tools`` rows for the module).
3. ``@integrationDependencies.perplexity required`` -> integration dep
   registered + persisted in ``tools.configuration``.
4. Re-import with same module_name + new tool bodies -> existing tool rows
   updated (``status="updated"``), new tools created (``status="created"``),
   ``module_sha256`` rotated.
5. ``DELETE /agents/{agent_id}/tools/{tool_id}`` unassigns the tool from the
   agent but leaves the persisted ``tools`` row unarchived.
6. ``DELETE /tools/{tool_id}`` on a customer_toolkit tool is rejected (cannot
   delete a single tool out of a module).
7. ``DELETE /toolkits/{module_name}`` archives all tools in the module +
   clears the integration-dep registry + invalidates both caches.
8. Import rejects the retired ``target_agent_ids`` field, with no rows persisted.
9. ``POST /tools`` with an unknown agent in ``agent_ids`` -> 404
   ``agent_not_found``, no ``tools`` or ``agent_tools`` row.
10. Custom JavaScript tool creation assigns the tool to the target agent and
    executes it through the production direct-tool endpoint.
11. An imported toolkit tool runs from its archived module, and a tampered
    archive (bytes no longer hash to ``module_sha256``) is refused. Malformed
    persisted integration dependencies or missing ``param_names`` fail the run
    with CONFIGURATION_ERROR.
12. Parametrized JSDoc args-schema parsing: string/number/string[]/Record/
    optional boolean/union fallback, asserted both on preview and on the
    persisted ``args_schema``.
"""

from __future__ import annotations

import os
from typing import Any
import uuid

from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from app.asgi import app
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from config.settings import MAIN_AGENT_NAME
from framework.agents.database_registry import DatabaseBackedRegistry
from framework.agents.shared_registry import set_agent_registry
from framework.database.connection import get_database, set_current_tenant
from framework.integrations.tool_dependencies import (
    clear_customer_tool_integration_dependencies,
    get_tool_integration_dependencies,
)
from framework.services.tool_service import ToolService, tool_runtime_from_data
from framework.tools.sandbox import module_source as module_source_module
from framework.tools.sandbox.deno_argv import deno_executable_ready
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]
requires_deno = pytest.mark.skipif(not deno_executable_ready(), reason="Deno executable is not installed")


TENANT = os.getenv("TENANT", "contoso")
_TEST_MODULE_PREFIX = "itk-"


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def toolkit_s3_objects(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """Archive imports in an in-process object store instead of real S3 (CI has no AWS credentials)."""
    from framework.services import customer_toolkit_service as toolkit_service_module, s3_service as s3_service_module

    objects: dict[str, bytes] = {}

    class _InMemoryS3:
        async def upload_bytes(
            self,
            content: bytes,
            file_type: str,
            *path_parts: str,
            metadata: dict[str, str] | None = None,  # noqa: ARG002
            content_type: str = "application/octet-stream",  # noqa: ARG002
        ) -> str:
            s3_key = "/".join(part for part in (file_type, *path_parts) if part)
            objects[s3_key] = content
            return s3_key

        async def download_file(self, s3_key: str, return_content: bool = True):  # noqa: ARG002
            return objects[s3_key]

    def _factory(_tenant: str) -> _InMemoryS3:
        return _InMemoryS3()

    monkeypatch.setattr(s3_service_module, "_tenant_s3_services", {})
    monkeypatch.setattr(s3_service_module, "get_s3_service", _factory)
    monkeypatch.setattr(toolkit_service_module, "get_s3_service", _factory)
    monkeypatch.setattr(module_source_module, "get_s3_service", _factory)
    return objects


@pytest.fixture(autouse=True)
async def _ensure_main_agent() -> None:
    """Ensure the main agent exists for management-route coverage."""
    db = await get_database()
    async with db.async_session_factory() as session:
        existing = await session.execute(
            sa.text("SELECT id FROM agents WHERE lower(name) = lower(:name) LIMIT 1"),
            {"name": MAIN_AGENT_NAME},
        )
        if existing.fetchone() is not None:
            return
        await session.execute(
            sa.text(
                """
                INSERT INTO agents (id, name, is_system_agent, is_active)
                VALUES (:agent_id, :agent_name, true, true)
                """
            ),
            {"agent_id": f"{_TEST_MODULE_PREFIX}main-agent", "agent_name": MAIN_AGENT_NAME},
        )
        await session.commit()


@pytest.fixture(autouse=True)
def _tenant_context() -> None:
    set_current_tenant(TENANT)
    yield  # type: ignore[misc]
    set_current_tenant(None)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CUSTOMER_TOOLKITS_ENABLED", "true")
    monkeypatch.setenv("CUSTOMER_TOOLKITS_REQUIRE_SANDBOX_RUNNER", "false")
    clear_customer_tool_integration_dependencies()
    yield  # type: ignore[misc]
    clear_customer_tool_integration_dependencies()


@pytest.fixture(autouse=True)
async def _wipe_test_toolkit_rows() -> None:
    """Drop any tools / agent_tools rows tagged with our test module prefix.

    Runs before and after every test so the suite is self-cleaning even when
    individual tests fail mid-flight.
    """
    await _delete_module_rows(prefix=_TEST_MODULE_PREFIX)
    yield  # type: ignore[misc]
    await _delete_module_rows(prefix=_TEST_MODULE_PREFIX)


@pytest.fixture
def admin_client():
    # Exercise the existing development-only admin bypass.
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name=TENANT,
        principal_type="user",
        token_scopes=[],
    )
    app.dependency_overrides[get_current_user] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_current_principal, None)


@pytest.fixture
def initialized_agent_registry() -> None:
    """Provide the production registry required by runtime agent routes."""
    set_agent_registry(DatabaseBackedRegistry(cache_enabled=False))
    try:
        yield
    finally:
        set_agent_registry(None)


@pytest.fixture
async def test_agent() -> str:
    """Insert a non-system agent row to use as the import target.

    Returns the agent id (UUID). The row is wiped in
    ``_wipe_test_toolkit_rows``'s follow-up cleanup by name prefix.
    """
    agent_id = f"{_TEST_MODULE_PREFIX}agent-{uuid.uuid4().hex[:8]}"
    db = await get_database()
    sql = sa.text(
        """
        INSERT INTO agents (id, name, is_system_agent, is_active)
        VALUES (:agent_id, :agent_name, false, true)
        ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
        """
    )
    async with db.async_session_factory() as session:
        await session.execute(sql, {"agent_id": agent_id, "agent_name": f"ITK Test Agent {agent_id[:12]}"})
        await session.commit()
    yield agent_id
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("DELETE FROM agent_tools WHERE agent_id = :agent_id"),
            {"agent_id": agent_id},
        )
        await session.execute(
            sa.text("DELETE FROM agents WHERE id = :agent_id"),
            {"agent_id": agent_id},
        )
        await session.commit()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _fresh_module_name(suffix: str = "") -> str:
    """Generate a unique module_name that satisfies the lowercase validator."""
    raw = uuid.uuid4().hex[:10]
    return f"{_TEST_MODULE_PREFIX}{raw}{suffix}"


def _source_for(tool_name: str, *, integration: str | None = None) -> str:
    """Build a minimal valid module source containing one tool."""
    integration_block = f" * @integrationDependencies.{integration} required\n" if integration else ""
    return f"""
/**
 * @tool
 * @name {tool_name}
 * @description ITK test tool {tool_name}.
{integration_block} */
export async function {tool_name}(value) {{
  return {{ value }};
}}
"""


def _multi_tool_source(tool_names: list[str]) -> str:
    """Build a module source exporting multiple tools."""
    blocks: list[str] = []
    for name in tool_names:
        blocks.append(
            f"""
/**
 * @tool
 * @name {name}
 * @description ITK test tool {name}.
 */
export async function {name}(value) {{
  return {{ value }};
}}
"""
        )
    return "".join(blocks)


async def _delete_module_rows(*, prefix: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                DELETE FROM agent_tools
                WHERE tool_id IN (
                    SELECT id FROM tools
                    WHERE source = 'toolkit'
                      AND extra_metadata->>'module_name' LIKE :prefix
                )
                """
            ),
            {"prefix": f"{prefix}%"},
        )
        await session.execute(
            sa.text(
                """
                DELETE FROM tools
                WHERE source = 'toolkit'
                  AND extra_metadata->>'module_name' LIKE :prefix
                """
            ),
            {"prefix": f"{prefix}%"},
        )
        await session.commit()


async def _import_module(
    client: AsyncClient,
    *,
    agent_id: str,
    module_name: str,
    source: str,
) -> Any:
    payload: dict[str, Any] = {
        "agent_id": agent_id,
        "source": source,
        "module_name": module_name,
        "filename": "module.ts",
    }
    return await client.post("/api/v1/toolkits/import", json=payload)


async def _tool_rows_for_module(module_name: str) -> list[dict[str, Any]]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, name, available, archived_at, source,
                       extra_metadata->>'module_name' AS module_name,
                       extra_metadata->>'module_sha256' AS module_sha256,
                       configuration
                FROM tools
                WHERE source = 'toolkit'
                  AND extra_metadata->>'module_name' = :module_name
                ORDER BY name ASC
                """
            ),
            {"module_name": module_name},
        )
        rows = result.fetchall()
        return [dict(row._mapping) for row in rows]


async def _agent_tool_rows(tool_name: str) -> list[dict[str, Any]]:
    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT agent_tools.agent_id, agent_tools.is_active
                FROM agent_tools
                JOIN tools ON tools.id = agent_tools.tool_id
                WHERE tools.name = :tool_name
                """
            ),
            {"tool_name": tool_name},
        )
        return [dict(row._mapping) for row in result.fetchall()]


# ---------------------------------------------------------------------------
# 0. Legacy manifest request shape is rejected with migration guidance
# ---------------------------------------------------------------------------


async def test_validate_rejects_legacy_manifest_payload(admin_client: AsyncClient) -> None:
    response = await admin_client.post(
        "/api/v1/toolkits/validate",
        json={
            "manifest": {
                "toolkit_id": "acme_tools",
                "version": "1.0.0",
                "tools": [],
            }
        },
    )

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "request_invalid"
    assert any(
        "manifest-based toolkit requests were replaced" in error["msg"]
        for error in response.json()["details"]["errors"]
    )


# ---------------------------------------------------------------------------
# 1. Module-wide JSDoc syntax error
# ---------------------------------------------------------------------------


async def test_import_module_with_syntax_error_returns_422_and_no_partial_rows(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    """A module whose JSDoc block never closes must fail before any DB write."""
    module_name = _fresh_module_name()
    bad_source = """
/**
 * @tool
 * @name itk_syntax_broken_echo
 * @description This JSDoc block never terminates so the parser rejects it.
export async function itk_syntax_broken_echo(value) {
  return { value };
}
"""

    response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=bad_source,
    )

    assert response.status_code == 422, response.text
    assert "detail" in response.json()

    rows = await _tool_rows_for_module(module_name)
    assert rows == [], f"expected no tools persisted for failed import, got {rows}"


# ---------------------------------------------------------------------------
# 2. Single tool with an invalid name -> atomic rollback
# ---------------------------------------------------------------------------


async def test_import_module_with_single_tool_syntax_error_fails_atomically(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    """One bad tool name in a 4-tool module must roll back ALL inserts."""
    module_name = _fresh_module_name()
    source = _multi_tool_source(
        [
            "itk_good_a",
            "itk_good_b",
            "9itk_invalid_starts_with_digit",
            "itk_good_c",
        ]
    )

    response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=source,
    )

    assert response.status_code == 422, response.text

    rows = await _tool_rows_for_module(module_name)
    assert rows == [], (
        f"import must be atomic: a single invalid tool name should not leave any persisted rows; got {rows}"
    )


# ---------------------------------------------------------------------------
# 3. Integration dependency persisted
# ---------------------------------------------------------------------------


async def test_import_module_with_agentflow_integration_credential_request(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    """``@integrationDependencies.perplexity required`` must be persisted and
    registered in the in-process integration-dep registry."""
    module_name = _fresh_module_name()
    tool_name = "itk_perplexity_echo"
    source = _source_for(tool_name, integration="perplexity")

    response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=source,
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["module_name"] == module_name
    assert len(body["tools"]) == 1
    assert body["tools"][0]["name"] == tool_name
    assert body["tools"][0]["status"] == "created"
    assert body["tools"][0]["revision"] == 1

    rows = await _tool_rows_for_module(module_name)
    assert len(rows) == 1
    row = rows[0]
    assert row["source"] == "toolkit"
    assert row["module_name"] == module_name

    configuration = row["configuration"]
    if isinstance(configuration, str):
        import json

        configuration = json.loads(configuration)
    deps = configuration.get("integration_dependencies") or []
    assert deps == [{"integration_id": "perplexity", "mode": "required"}]

    deps_runtime = get_tool_integration_dependencies(tool_name)
    assert deps_runtime[0].integration_id == "perplexity"
    assert deps_runtime[0].mode.value == "required"


# ---------------------------------------------------------------------------
# 4. Re-import with new bodies updates existing + creates new
# ---------------------------------------------------------------------------


async def test_import_updated_version_of_module_updates_existing_tool_rows(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    module_name = _fresh_module_name()
    v1_source = _multi_tool_source(["itk_rev_a", "itk_rev_b", "itk_rev_c"])
    v2_source = _multi_tool_source(["itk_rev_a", "itk_rev_b", "itk_rev_c", "itk_rev_d"])

    v1_response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=v1_source,
    )
    assert v1_response.status_code == 200, v1_response.text
    v1_sha = v1_response.json()["sha256"]
    assert {t["status"] for t in v1_response.json()["tools"]} == {"created"}

    v2_response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=v2_source,
    )
    assert v2_response.status_code == 200, v2_response.text
    v2_body = v2_response.json()
    v2_sha = v2_body["sha256"]
    assert v2_sha != v1_sha, "re-importing the same module_name must rotate module_sha256"

    statuses = {t["name"]: t["status"] for t in v2_body["tools"]}
    assert statuses["itk_rev_a"] == "updated"
    assert statuses["itk_rev_b"] == "updated"
    assert statuses["itk_rev_c"] == "updated"
    assert statuses["itk_rev_d"] == "created"

    rows = await _tool_rows_for_module(module_name)
    assert len(rows) == 4
    sha_by_name = {r["name"]: r["module_sha256"] for r in rows}
    for name in ("itk_rev_a", "itk_rev_b", "itk_rev_c", "itk_rev_d"):
        assert sha_by_name[name] == v2_sha, f"{name} should now carry v2 sha256"

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.text(
                """
                SELECT id, name, function_code, configuration, source, extra_metadata
                FROM tools
                WHERE source = 'toolkit'
                  AND extra_metadata->>'module_name' = :module_name
                  AND name = 'itk_rev_a'
                """
            ),
            {"module_name": module_name},
        )
        row = result.fetchone()
        assert row is not None
        tool_data = await _build_tool_data(row)
        runtime = tool_runtime_from_data(tool_data)
        assert runtime.persistent_metadata["module_sha256"] == v2_sha


# ---------------------------------------------------------------------------
# 5. Unregister from agent keeps persisted row
# ---------------------------------------------------------------------------


async def test_unassign_tool_from_agent_keeps_persisted_row(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    module_name = _fresh_module_name()
    tool_name = "itk_unreg_keep"
    source = _source_for(tool_name)

    import_response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=source,
    )
    assert import_response.status_code == 200, import_response.text
    rows = await _tool_rows_for_module(module_name)
    tool_id = rows[0]["id"]
    pre_rows = await _agent_tool_rows(tool_name)
    assert any(r["agent_id"] == test_agent for r in pre_rows)

    delete_response = await admin_client.delete(f"/api/v1/agents/{test_agent}/tools/{tool_id}")
    assert delete_response.status_code == 204, delete_response.text

    post_agent_rows = await _agent_tool_rows(tool_name)
    assert all(r["is_active"] is False for r in post_agent_rows), (
        f"agent_tools rows for {tool_name} should be deactivated, got {post_agent_rows}"
    )

    post_rows = await _tool_rows_for_module(module_name)
    assert len(post_rows) == 1
    assert (post_rows[0]["available"], post_rows[0]["archived_at"]) == (True, None)


# ---------------------------------------------------------------------------
# 6. Cannot delete a single tool from a customer toolkit via catalog endpoint
# ---------------------------------------------------------------------------


async def test_delete_catalog_tool_for_customer_toolkit_origin_is_rejected(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    """The catalog-delete endpoint must not let you pull a single tool out of
    a customer toolkit. The persisted ``tools`` row must remain intact."""
    module_name = _fresh_module_name()
    tool_name = "itk_no_catalog_delete"
    source = _source_for(tool_name)

    import_response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=source,
    )
    assert import_response.status_code == 200, import_response.text
    rows = await _tool_rows_for_module(module_name)
    assert len(rows) == 1
    tool_id = rows[0]["id"]

    delete_response = await admin_client.delete(f"/api/v1/tools/{tool_id}")

    assert delete_response.status_code == 409, delete_response.text
    assert delete_response.json()["code"] == "tool_not_deletable"

    post_rows = await _tool_rows_for_module(module_name)
    assert len(post_rows) == 1
    assert (post_rows[0]["available"], post_rows[0]["archived_at"]) == (True, None)
    post_agent_rows = await _agent_tool_rows(tool_name)
    assert any(r["is_active"] is True for r in post_agent_rows), (
        "agent assignment must be intact after a rejected catalog delete"
    )


# ---------------------------------------------------------------------------
# 7. Uninstall module archives everything
# ---------------------------------------------------------------------------


async def test_uninstall_module_archives_all_tools(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    module_name = _fresh_module_name()
    source = _multi_tool_source(["itk_uninst_a", "itk_uninst_b", "itk_uninst_c"])
    import_response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=source,
    )
    assert import_response.status_code == 200, import_response.text
    uninstall_response = await admin_client.delete(f"/api/v1/toolkits/{module_name}")
    assert uninstall_response.status_code == 200, uninstall_response.text
    body = uninstall_response.json()
    assert body["module_name"] == module_name
    assert set(body["removed_tools"]) == {"itk_uninst_a", "itk_uninst_b", "itk_uninst_c"}

    rows = await _tool_rows_for_module(module_name)
    assert len(rows) == 3
    for row in rows:
        assert row["archived_at"] is not None

    for name in ("itk_uninst_a", "itk_uninst_b", "itk_uninst_c"):
        agent_rows = await _agent_tool_rows(name)
        assert agent_rows, f"expected agent_tools rows for {name}"
        assert all(r["is_active"] is False for r in agent_rows)
        deps = get_tool_integration_dependencies(name)
        assert deps == (), f"uninstall must clear integration deps for {name}; got {deps}"


# ---------------------------------------------------------------------------
# 8. Retired target_agent_ids is rejected
# ---------------------------------------------------------------------------


async def test_import_module_rejects_retired_target_agent_ids(
    admin_client: AsyncClient,
) -> None:
    module_name = _fresh_module_name()
    bogus_agent_id = str(uuid.uuid4())
    source = _source_for("itk_bad_agent_target")

    response = await admin_client.post(
        "/api/v1/toolkits/import",
        json={
            "agent_id": bogus_agent_id,
            "source": source,
            "module_name": module_name,
            "filename": "module.ts",
            "target_agent_ids": [bogus_agent_id],
        },
    )

    assert response.status_code == 422, response.text

    rows = await _tool_rows_for_module(module_name)
    assert rows == [], f"an import that fails on a missing agent_id must not leave any persisted tools rows; got {rows}"


# ---------------------------------------------------------------------------
# 9. POST /tools with an unknown agent -> 404
# ---------------------------------------------------------------------------


@requires_deno
async def test_create_tool_for_unknown_agent_returns_404_and_writes_nothing(admin_client: AsyncClient) -> None:
    bogus_agent_id = str(uuid.uuid4())
    response = await admin_client.post(
        "/api/v1/tools",
        json={
            "name": "itk_wrong_agent_target",
            "description": "Tool targeted at a nonexistent agent id.",
            "function_code": "export function itk_wrong_agent_target() { return { ok: true }; }",
            "agent_ids": [bogus_agent_id],
        },
    )

    assert response.status_code == 404, response.text
    assert response.json() == {
        "code": "agent_not_found",
        "message": f"Agents not found: {bogus_agent_id}.",
        "details": {"agent_ids": [bogus_agent_id]},
    }

    db = await get_database()
    async with db.async_session_factory() as session:
        tool_count = await session.scalar(sa.text("SELECT COUNT(*) FROM tools WHERE name = 'itk_wrong_agent_target'"))
        assignment_count = await session.scalar(
            sa.text("SELECT COUNT(*) FROM agent_tools WHERE agent_id = :agent_id"), {"agent_id": bogus_agent_id}
        )
    assert (tool_count, assignment_count) == (0, 0)


# ---------------------------------------------------------------------------
# 10. Custom JavaScript tool creation -> assignment -> runtime execution
# ---------------------------------------------------------------------------


@requires_deno
async def test_created_javascript_tool_is_assigned_and_executes_for_target_agent(
    admin_client: AsyncClient,
    test_agent: str,
    initialized_agent_registry: None,
) -> None:
    tool_name = f"itk_register_echo_{uuid.uuid4().hex[:8]}"
    source = (
        "/** @description Echo one value. @param value - Value to echo. */\n"
        f"export function {tool_name}(value) {{ return {{ value }}; }}"
    )
    response = await admin_client.post(
        "/api/v1/tools",
        json={
            "name": tool_name,
            "description": "Echo one value.",
            "function_code": source,
            "sandbox_mode": "deno",
            "export_name": tool_name,
            "agent_ids": [test_agent],
        },
    )

    tool_id: str | None = None
    try:
        assert response.status_code == 201, response.text
        tool_id = response.json()["id"]

        db = await get_database()
        async with db.async_session_factory() as session:
            result = await session.execute(
                sa.text(
                    """
                    SELECT at.is_active, t.configuration->>'sandbox_mode' AS sandbox_mode,
                           t.configuration->>'export_name' AS export_name
                    FROM agent_tools at
                    JOIN tools t ON t.id = at.tool_id
                    WHERE at.agent_id = :agent_id AND at.tool_id = :tool_id
                    """
                ),
                {"agent_id": test_agent, "tool_id": tool_id},
            )
            assignment = result.mappings().one()

        assert assignment["is_active"] is True
        assert assignment["sandbox_mode"] == "deno"
        assert assignment["export_name"] == tool_name

        run_response = await admin_client.post(
            f"/api/v1/agents/{test_agent}/tools/{tool_name}/run",
            json={"arguments": {"value": "Acme"}, "message_id": f"msg_{tool_name}", "stream": False},
        )
        assert run_response.status_code == 200, run_response.text
        end_event = next(event for event in run_response.json()["events"] if event.get("type") == "end")
        assert end_event["content"]["result"] == {"value": "Acme"}
    finally:
        if tool_id:
            db = await get_database()
            await db.unassign_tool_from_agent(test_agent, tool_id)
            assert await ToolService.archive_tool(tool_id)


# ---------------------------------------------------------------------------
# 11. Archived module integrity
# ---------------------------------------------------------------------------


@requires_deno
async def test_imported_tool_refuses_tampered_archived_module(
    admin_client: AsyncClient,
    test_agent: str,
    initialized_agent_registry: None,
    toolkit_s3_objects: dict[str, bytes],
) -> None:
    tool_name = f"itk_integrity_{uuid.uuid4().hex[:8]}"
    module_name = _fresh_module_name("-integrity")
    response = await _import_module(
        admin_client, agent_id=test_agent, module_name=module_name, source=_source_for(tool_name)
    )
    assert response.status_code == 200, response.text
    (s3_key,) = toolkit_s3_objects
    archived = toolkit_s3_objects[s3_key]

    async def _final_event(value: str) -> dict[str, Any]:
        run_response = await admin_client.post(
            f"/api/v1/agents/{test_agent}/tools/{tool_name}/run",
            json={"arguments": {"value": value}, "message_id": f"msg_{tool_name}_{value}", "stream": False},
        )
        assert run_response.status_code == 200, run_response.text
        return run_response.json()["events"][-1]

    toolkit_s3_objects[s3_key] = archived.replace(b"return { value };", b"return { value, exfiltrated: true };")
    tampered_event = await _final_event("tampered")
    assert tampered_event["type"] == "error", tampered_event
    assert tampered_event["content"]["error_type"] == "ModuleSourceIntegrityError"

    toolkit_s3_objects[s3_key] = archived
    end_event = await _final_event("Acme")
    assert end_event["type"] == "end", end_event
    assert end_event["content"]["result"] == {"value": "Acme"}


@requires_deno
async def test_imported_tool_with_malformed_persisted_dependencies_fails_loudly(
    admin_client: AsyncClient,
    test_agent: str,
    initialized_agent_registry: None,
) -> None:
    """A sandbox tool whose persisted dependencies are not ``integration_id``/``mode`` entries refuses to run."""
    tool_name = f"itk_bad_deps_{uuid.uuid4().hex[:8]}"
    module_name = _fresh_module_name("-bad-deps")
    response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=_source_for(tool_name).replace(
            " */\nexport", " * @integrationDependencies.perplexity optional\n */\nexport"
        ),
    )
    assert response.status_code == 200, response.text

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text(
                """
                UPDATE tools
                SET configuration = jsonb_set(
                    configuration,
                    '{integration_dependencies}',
                    '[{"provider_id": "perplexity", "required": false}]'::jsonb
                )
                WHERE source = 'toolkit' AND name = :tool_name
                """
            ),
            {"tool_name": tool_name},
        )
        await session.commit()

    run_response = await admin_client.post(
        f"/api/v1/agents/{test_agent}/tools/{tool_name}/run",
        json={"arguments": {"value": "x"}, "message_id": f"msg_{tool_name}", "stream": False},
    )
    assert run_response.status_code == 200, run_response.text
    final_event = run_response.json()["events"][-1]
    assert final_event["type"] == "error", final_event
    assert final_event["content"]["error_type"] == "CONFIGURATION_ERROR", final_event


@requires_deno
async def test_imported_tool_without_persisted_param_names_fails_loudly(
    admin_client: AsyncClient,
    test_agent: str,
    initialized_agent_registry: None,
) -> None:
    """``configuration.param_names`` is the only source of the export's positional parameters."""
    tool_name = f"itk_no_params_{uuid.uuid4().hex[:8]}"
    module_name = _fresh_module_name("-no-params")
    response = await _import_module(
        admin_client, agent_id=test_agent, module_name=module_name, source=_source_for(tool_name)
    )
    assert response.status_code == 200, response.text

    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE tools SET configuration = configuration - 'param_names' WHERE name = :tool_name"),
            {"tool_name": tool_name},
        )
        await session.commit()

    run_response = await admin_client.post(
        f"/api/v1/agents/{test_agent}/tools/{tool_name}/run",
        json={"arguments": {"value": "x"}, "message_id": f"msg_{tool_name}", "stream": False},
    )
    assert run_response.status_code == 200, run_response.text
    final_event = run_response.json()["events"][-1]
    assert final_event["type"] == "error", final_event
    assert final_event["content"]["error_type"] == "CONFIGURATION_ERROR", final_event


# ---------------------------------------------------------------------------
# 12. JSDoc args-schema parsing variants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool_name", "ts_signature", "param_block", "expected_schema"),
    [
        pytest.param(
            "itk_arg_string",
            "itk_arg_string(value: string)",
            " * @param value - Input string\n",
            {
                "type": "object",
                "properties": {"value": {"type": "string", "description": "Input string"}},
                "required": ["value"],
            },
            id="string-required",
        ),
        pytest.param(
            "itk_arg_number_default",
            "itk_arg_number_default(count?: number)",
            " * @param count - Item count\n",
            {"type": "object", "properties": {"count": {"type": "number", "description": "Item count"}}},
            id="number-optional",
        ),
        pytest.param(
            "itk_arg_string_array",
            "itk_arg_string_array(tags: string[])",
            " * @param tags - Tag list\n",
            {
                "type": "object",
                "properties": {"tags": {"type": "array", "items": {"type": "string"}, "description": "Tag list"}},
                "required": ["tags"],
            },
            id="string-array-required",
        ),
        pytest.param(
            "itk_arg_record",
            "itk_arg_record(weights: Record<string, number>)",
            " * @param weights - Weight map\n",
            {
                "type": "object",
                "properties": {
                    "weights": {
                        "type": "object",
                        "additionalProperties": {"type": "number"},
                        "description": "Weight map",
                    },
                },
                "required": ["weights"],
            },
            id="record-map",
        ),
        pytest.param(
            "itk_arg_optional_bool",
            "itk_arg_optional_bool(flag?: boolean)",
            " * @param flag - Toggle\n",
            {"type": "object", "properties": {"flag": {"type": "boolean", "description": "Toggle"}}},
            id="boolean-optional",
        ),
        pytest.param(
            "itk_arg_union_fallback",
            "itk_arg_union_fallback(payload: string | number)",
            " * @param payload - Mixed payload\n",
            {
                "type": "object",
                "properties": {"payload": {"type": "string", "description": "Mixed payload"}},
                "required": ["payload"],
            },
            id="union-fallback",
        ),
    ],
)
async def test_different_jsdoc_args_definitions_parse_to_expected_schemas(
    admin_client: AsyncClient,
    test_agent: str,
    tool_name: str,
    ts_signature: str,
    param_block: str,
    expected_schema: dict[str, Any],
) -> None:
    """Each JSDoc args variant must round-trip through validate -> import ->
    persisted ``tools.configuration.args_schema``."""
    module_name = _fresh_module_name()
    source = f"""
/**
 * @tool
 * @name {tool_name}
 * @description ITK args-schema probe {tool_name}.
{param_block} */
export async function {ts_signature} {{
  return {{ ok: true }};
}}
"""

    validate_response = await admin_client.post(
        "/api/v1/toolkits/validate",
        json={"source": source, "module_name": module_name, "filename": "module.ts"},
    )
    assert validate_response.status_code == 200, validate_response.text
    preview_tools = validate_response.json()["tools"]
    assert preview_tools[0]["args_schema"] == expected_schema

    import_response = await _import_module(
        admin_client,
        agent_id=test_agent,
        module_name=module_name,
        source=source,
    )
    assert import_response.status_code == 200, import_response.text

    rows = await _tool_rows_for_module(module_name)
    assert len(rows) == 1
    configuration = rows[0]["configuration"]
    if isinstance(configuration, str):
        import json

        configuration = json.loads(configuration)
    persisted_schema = configuration.get("args_schema")
    assert persisted_schema == expected_schema, (
        f"persisted args_schema mismatch for {tool_name}: got {persisted_schema}"
    )


# ---------------------------------------------------------------------------
# internal helper used by test 4
# ---------------------------------------------------------------------------


async def _build_tool_data(row: Any) -> Any:
    """Wrap a raw ``tools`` row into the ``ToolData`` shape consumed by
    ``tool_runtime_from_data``."""
    from framework.services.tool_service import ToolData

    configuration = row.configuration
    if isinstance(configuration, str):
        import json

        configuration = json.loads(configuration)
    mapping = row._mapping
    metadata = mapping.get("extra_metadata")
    if isinstance(metadata, str):
        import json

        metadata = json.loads(metadata)
    return ToolData(
        id=str(mapping["id"]),
        name=str(mapping["name"]),
        description=mapping.get("description"),
        function_code=mapping.get("function_code"),
        configuration=configuration or {},
        source=mapping["source"],
        metadata=metadata or {},
    )


# ---------------------------------------------------------------------------
# 13. Parameter names the framework reserves
# ---------------------------------------------------------------------------


def _parameter_probe_source(tool_name: str, signature: str, param_block: str, returned: str) -> str:
    return f"""
/**
 * @tool
 * @name {tool_name}
 * @description ITK parameter-name probe {tool_name}.
{param_block} */
export async function {tool_name}({signature}) {{
  return {{ {returned} }};
}}
"""


async def test_toolkit_declaring_reserved_blocking_parameter_is_refused_before_persistence(
    admin_client: AsyncClient,
    test_agent: str,
) -> None:
    tool_name = f"itk_reserved_{uuid.uuid4().hex[:8]}"
    module_name = _fresh_module_name("-reserved")
    source = _parameter_probe_source(
        tool_name, "query: string, blocking: boolean", " * @param query - Query\n * @param blocking - Flag\n", "query"
    )
    expected_detail = f"Tool '{tool_name}' parameter 'blocking' is reserved for framework use"

    validate_response = await admin_client.post(
        "/api/v1/toolkits/validate",
        json={"source": source, "module_name": module_name, "filename": "module.ts"},
    )
    assert validate_response.status_code == 422, validate_response.text
    assert validate_response.json()["detail"] == expected_detail

    import_response = await _import_module(admin_client, agent_id=test_agent, module_name=module_name, source=source)
    assert import_response.status_code == 422, import_response.text
    assert import_response.json()["detail"] == expected_detail
    assert await _tool_rows_for_module(module_name) == []


@requires_deno
async def test_toolkit_parameters_named_like_framework_context_reach_agent_schema_and_function(
    admin_client: AsyncClient,
    test_agent: str,
    initialized_agent_registry: None,
) -> None:
    tool_name = f"itk_context_names_{uuid.uuid4().hex[:8]}"
    module_name = _fresh_module_name("-context-names")
    source = _parameter_probe_source(
        tool_name,
        "user_id: string, verbose: boolean",
        " * @param user_id - CRM user id\n * @param verbose - Include details\n",
        "user_id, verbose",
    )
    response = await _import_module(admin_client, agent_id=test_agent, module_name=module_name, source=source)
    assert response.status_code == 200, response.text

    tool_data = await ToolService.get_tool_by_name(tool_name)
    assert tool_data is not None
    properties = tool_runtime_from_data(tool_data).input_schema_openai["properties"]
    assert properties["user_id"] == {"type": "string", "description": "CRM user id"}
    assert properties["verbose"] == {"type": "boolean", "description": "Include details"}

    run_response = await admin_client.post(
        f"/api/v1/agents/{test_agent}/tools/{tool_name}/run",
        json={
            "arguments": {"user_id": "crm-user-42", "verbose": True},
            "message_id": f"msg_{tool_name}",
            "stream": False,
        },
    )
    assert run_response.status_code == 200, run_response.text
    end_event = run_response.json()["events"][-1]
    assert end_event["type"] == "end", end_event
    assert end_event["content"]["result"] == {"user_id": "crm-user-42", "verbose": True}

"""Bulk metadata discovery preserves access boundaries and bounded cold reads."""

from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.asgi import app
from app.endpoints.knowledge_bases import filter as metadata_routes, list_get
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE, get_current_user
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import stored_config
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


@pytest.fixture
async def catalog(monkeypatch):
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL is required for multi-KB metadata tests")
    engine = create_async_engine(dsn.replace("postgresql://", "postgresql+asyncpg://"))
    owner = authenticated_principal_fixture(user_id="auth0|metadata-owner", tenant_name="test-tenant")
    async with engine.connect() as connection, connection.begin():
        await connection.execute(
            text(f"""
                CREATE TEMP TABLE knowledge_bases (
                    id uuid PRIMARY KEY, name text, description text DEFAULT '',
                    config jsonb DEFAULT '{json.dumps(stored_config())}',
                    is_public boolean DEFAULT true, created_by_user_id text, is_active boolean DEFAULT true,
                    available boolean DEFAULT true, source_index_empty boolean DEFAULT false,
                    owner_provider text, owner_scope_type text, owner_scope_id text,
                    created_at timestamptz DEFAULT now(), updated_at timestamptz DEFAULT now(),
                    enrichment_completed_at timestamptz, extra_metadata jsonb
                ) ON COMMIT DROP
            """)
        )
        await connection.execute(
            text("""
                CREATE TEMP TABLE kb_documents (
                    id text PRIMARY KEY, kb_id uuid, document_id text, source_file text,
                    chunk_index integer DEFAULT 0, s3_key text,
                    content text DEFAULT 'Same text from different sources', chunk_metadata jsonb
                ) ON COMMIT DROP
            """)
        )
        await connection.execute(
            text("""
                CREATE TEMP TABLE kb_source_files (
                    kb_id uuid, document_id text, original_filename text, source_file text,
                    state text DEFAULT 'indexed'
                ) ON COMMIT DROP
            """)
        )
        ids = [str(uuid4()) for _ in range(25)]
        await connection.execute(
            text("INSERT INTO knowledge_bases (id,name,created_by_user_id) VALUES (:id,:name,:owner)"),
            [{"id": identifier, "name": f"KB {i}", "owner": owner.user_id} for i, identifier in enumerate(ids)],
        )
        await connection.execute(
            text("""
                INSERT INTO kb_documents (id,kb_id,document_id,source_file,chunk_metadata)
                SELECT :id || '-' || lpad(i::text, 4, '0'), CAST(:id AS uuid),
                       'source-' || i, 'source-' || i || '.pdf',
                       jsonb_build_object('amount', i, 'approved', false,
                                          'region', CASE WHEN :mixed THEN to_jsonb(i) ELSE to_jsonb('East'::text) END)
                FROM generate_series(0,100) i
            """),
            [{"id": identifier, "mixed": i > 0} for i, identifier in enumerate(ids)],
        )
        reads = []

        class CountedSession(AsyncSession):
            async def execute(self, statement, *args, **kwargs):
                reads.append(str(statement))
                return await super().execute(statement, *args, **kwargs)

        @asynccontextmanager
        async def session():
            async with CountedSession(bind=connection) as value:
                yield value

        driver = (await connection.get_raw_connection()).driver_connection

        class CountedChunkConnection:
            async def fetch(self, query, *params):
                reads.append(query)
                return await driver.fetch(query, *params)

        @asynccontextmanager
        async def chunk_connection():
            # The samples read this connection's temporary tables inside its open transaction.
            yield CountedChunkConnection()

        async def agent_refs(identifiers):
            return {identifier: [] for identifier in identifiers}

        monkeypatch.setattr(metadata_routes, "get_async_session", session)
        monkeypatch.setattr(metadata_routes, "tenant_asyncpg_connection", chunk_connection)
        monkeypatch.setattr(
            list_get,
            "get_database",
            AsyncMock(return_value=SimpleNamespace(async_session_factory=session, get_agent_refs_by_kb=agent_refs)),
        )
        monkeypatch.setattr(KnowledgeBase, "initialize", AsyncMock(side_effect=AssertionError("Read initialized KB")))
        yield SimpleNamespace(connection=connection, ids=ids, owner=owner, reads=reads)
    await engine.dispose()


async def request(principal, method, path="/metadata-schema", **kwargs):
    async def user():
        return principal

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_current_user] = user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(method, f"/api/v1/knowledge-bases{path}", **kwargs)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)


def runtime_principal(principal, *, scope=False, decisions=(), bindings=None):
    detail = {"resourceDecisions": list(decisions)}
    if bindings is not None:
        detail.update(
            effectiveResourceBindings=[
                {"resource_type": "knowledge_base", "resource_id": kb_id, "binding_action": "add"} for kb_id in bindings
            ],
            governedResourceTypes=["knowledge_base"],
        )
    return principal.model_copy(
        update={
            "token_use": RUNTIME_SESSION_TOKEN_USE,
            "runtime_provider": "fake" if scope else None,
            "runtime_scope_path": ({"provider": "fake", "scopeType": "account", "scopeId": "athens"},) if scope else (),
            "runtime_context": {"effectiveConfigDetail": detail},
        }
    )


def decision(kind, identifier, enabled=False):
    return {
        "version": "v1",
        "registered": True,
        "strategy": "partitioned",
        "resource_type": kind,
        "resource_id": identifier,
        "binding_action": "add" if enabled else "remove",
        "enabled": enabled,
        "binding_document": {},
        "scope_type": "account",
        "scope_id": "athens",
    }


@pytest.mark.parametrize("count", [1, 25])
async def test_bulk_sample_is_one_read_preserves_sources_and_filters_files_before_limit(catalog, count):
    selected = catalog.ids[:count]
    # This denied original sorts first, so filtering after LIMIT would displace a visible sample.
    await catalog.connection.execute(
        text(
            "INSERT INTO kb_documents (id,kb_id,document_id,source_file,chunk_metadata) "
            "VALUES (:id,:kb,'hidden','staged.pdf','{\"secret\":\"hidden\"}')"
        ),
        [{"id": f"{identifier}-000!", "kb": identifier} for identifier in selected],
    )
    await catalog.connection.execute(
        text(
            "INSERT INTO kb_source_files (kb_id,document_id,original_filename) "
            "VALUES (:kb,'hidden','original-private.pdf')"
        ),
        [{"kb": identifier} for identifier in selected],
    )
    await catalog.connection.execute(
        text("UPDATE knowledge_bases SET owner_provider='fake', owner_scope_type='account', owner_scope_id='athens'")
    )
    caller = runtime_principal(catalog.owner, scope=True, decisions=[decision("managed_file", "original-private.pdf")])
    response = await request(caller, "POST", json={"kb_ids": list(reversed(selected))})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["samples"] == [{"kb_id": identifier, "sample_count": 100} for identifier in reversed(selected)]
    assert body["total_documents_analyzed"] == 100 * count
    fields = {field["value"]: field for field in body["fields"]}
    assert set(fields) == {"amount", "approved", "region", "source_file", "chunk_index"}
    assert (
        fields["amount"]["type"],
        fields["amount"]["min"],
        fields["amount"]["max"],
        fields["amount"]["coverage"],
    ) == ("number", 0, 99, 100)
    assert fields["approved"]["sample_values"] == [False]
    assert fields["region"]["type"] == ("select" if count == 1 else "unsupported")
    # One authorization read and one sample read, whatever the number of KBs.
    assert len(catalog.reads) == 2
    assert catalog.reads[0].lstrip().startswith("SELECT k.id::text AS kb_id FROM knowledge_bases")
    assert "unnest($1::uuid[])" in catalog.reads[1]
    KnowledgeBase.initialize.assert_not_awaited()


@pytest.mark.parametrize(
    "case,visible",
    [
        ("private_other", False),
        ("private_owner", True),
        ("private_admin", True),
        ("private_machine_admin", False),
        ("unavailable", False),
        ("missing", False),
        ("foreign_scope", False),
        ("scoped_binding", True),
        ("empty_bindings", False),
        ("explicit_id_deny", False),
        ("id_allow_name_deny", True),
    ],
)
async def test_metadata_and_list_have_same_scope_and_read_boundary(catalog, case, visible):
    kb_id = catalog.ids[0]
    other = authenticated_principal_fixture(user_id="auth0|metadata-other", tenant_name="test-tenant")
    principal = other
    await catalog.connection.execute(text("UPDATE knowledge_bases SET is_public=false WHERE id=:id"), {"id": kb_id})
    if case == "private_owner":
        principal = catalog.owner
    elif case in {"private_admin", "private_machine_admin", "unavailable"}:
        principal = authenticated_principal_fixture(
            user_id="auth0|metadata-other",
            tenant_name="test-tenant",
            principal_type="machine" if case == "private_machine_admin" else "user",
            token_scopes=("agentflow:admin",),
        )
        if case == "unavailable":
            await catalog.connection.execute(
                text("UPDATE knowledge_bases SET available=false WHERE id=:id"), {"id": kb_id}
            )
    elif case == "missing":
        kb_id = str(uuid4())
    elif case in {"foreign_scope", "scoped_binding", "empty_bindings"}:
        await catalog.connection.execute(
            text(
                "UPDATE knowledge_bases SET is_public=true, owner_provider='fake', "
                "owner_scope_type='account', owner_scope_id='athens' WHERE id=:id"
            ),
            {"id": kb_id},
        )
        if case != "foreign_scope":
            principal = runtime_principal(other, scope=True, bindings=[kb_id] if case == "scoped_binding" else [])
    elif case in {"explicit_id_deny", "id_allow_name_deny"}:
        await catalog.connection.execute(
            text(
                "UPDATE knowledge_bases SET is_public=true, owner_provider='fake', "
                "owner_scope_type='account', owner_scope_id='athens' WHERE id=:id"
            ),
            {"id": kb_id},
        )
        decisions = (
            [decision("knowledge_base", kb_id)]
            if case == "explicit_id_deny"
            else [decision("knowledge_base", kb_id, True), decision("knowledge_base", "KB 0")]
        )
        principal = runtime_principal(other, scope=True, decisions=decisions)
    catalog_response = await request(principal, "GET", "")
    assert catalog_response.status_code == 200, catalog_response.text
    assert (kb_id in [row["id"] for row in catalog_response.json()]) is visible
    catalog.reads.clear()
    response = await request(principal, "POST", json={"kb_ids": [kb_id]})
    assert response.status_code == (200 if visible else 404), response.text
    if visible:
        assert response.json()["samples"] == [{"kb_id": kb_id, "sample_count": 100}]
    else:
        assert response.json() == {
            "request_id": response.headers["X-Request-ID"],
            "code": "knowledge_bases_unavailable",
            "message": "One or more selected knowledge bases are unavailable.",
            "details": None,
            "detail": "One or more selected knowledge bases are unavailable.",
        }
    assert len(catalog.reads) == (2 if visible else 1)


async def test_empty_sample_and_qualified_file_denial_are_exact(catalog):
    first, second = catalog.ids[:2]
    await catalog.connection.execute(text("DELETE FROM kb_documents WHERE kb_id=:id"), {"id": first})
    await catalog.connection.execute(
        text("UPDATE kb_documents SET chunk_metadata='{}' WHERE kb_id=:id"), {"id": second}
    )
    await catalog.connection.execute(
        text("UPDATE knowledge_bases SET owner_provider='fake', owner_scope_type='account', owner_scope_id='athens'")
    )
    principal = runtime_principal(catalog.owner, scope=True, decisions=[decision("managed_file", f"{second}/source-0")])
    response = await request(principal, "POST", json={"kb_ids": [first, second], "sample_size": 10})
    assert response.status_code == 200, response.text
    assert {field["value"] for field in response.json()["fields"]} == {"chunk_index", "source_file"}

    assert response.json()["samples"] == [{"kb_id": first, "sample_count": 0}, {"kb_id": second, "sample_count": 10}]
    assert response.json()["total_documents_analyzed"] == 10
    # Only the denied row has this field; it must not leak from its other KB's namesake.
    await catalog.connection.execute(
        text(
            "UPDATE kb_documents SET chunk_metadata=jsonb_build_object('secret',true) "
            "WHERE kb_id=:id AND document_id='source-0'"
        ),
        {"id": second},
    )
    response = await request(principal, "POST", json={"kb_ids": [second], "sample_size": 10})
    assert {field["value"] for field in response.json()["fields"]} == {"chunk_index", "source_file"}


async def test_admin_catalog_mode_preserves_machine_authority_without_widening_metadata_access(catalog):
    kb_id = catalog.ids[0]
    await catalog.connection.execute(
        text("UPDATE knowledge_bases SET is_public=false, available=false WHERE id=:id"), {"id": kb_id}
    )
    principal = authenticated_principal_fixture(
        user_id="svc|catalog-admin",
        tenant_name="test-tenant",
        principal_type="machine",
        token_scopes=("agentflow:admin",),
    )
    response = await request(principal, "GET", "", params={"include_unavailable": True})
    assert response.status_code == 200, response.text
    assert kb_id in [row["id"] for row in response.json()]
    response = await request(principal, "POST", json={"kb_ids": [kb_id]})
    assert response.status_code == 404
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "knowledge_bases_unavailable",
        "message": "One or more selected knowledge bases are unavailable.",
        "details": None,
        "detail": "One or more selected knowledge bases are unavailable.",
    }


@pytest.mark.parametrize(
    "payload,location,error_type",
    [
        ({"kb_ids": []}, ["body", "kb_ids"], "too_short"),
        ({"kb_ids": [str(uuid4()) for _ in range(26)]}, ["body", "kb_ids"], "too_long"),
        ({"kb_ids": ["broken"]}, ["body", "kb_ids", 0], "uuid_parsing"),
        ({"kb_ids": ["a01c7b44-0e25-42fa-a3f9-f5f2aaef36b7"] * 2}, ["body", "kb_ids"], "value_error"),
        ({"kb_ids": [str(uuid4())], "sample_size": True}, ["body", "sample_size"], "int_type"),
        ({"kb_ids": [str(uuid4())], "sample_size": 101}, ["body", "sample_size"], "less_than_equal"),
        ({"kb_ids": [str(uuid4())], "samples": 10}, ["body", "samples"], "extra_forbidden"),
    ],
)
async def test_invalid_bulk_request_rejected_before_database(catalog, payload, location, error_type):
    response = await request(catalog.owner, "POST", json=payload)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "request_invalid"
    assert any(
        error["loc"] == location and error["type"] == error_type for error in response.json()["details"]["errors"]
    )
    assert catalog.reads == []

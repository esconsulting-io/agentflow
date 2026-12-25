"""Migration 0366 gives ``kb_documents`` fixed title, description and context vector columns, on a real tenant database.

Each test owns a migrated tenant database and steps it back to 0365, where the runtime still added a column per
configured field. It seeds knowledge bases the way that runtime stored them (``section_title`` and ``summary``
fields, a custom field, a stale index) as raw rows, then runs the real Alembic upgrade. The KB that indexed its
titles under ``section_title`` keeps them and is found by its title through ``title_embedding``; every rewritten KB
carries the 0366-era fingerprint of its rewritten settings on its stored chunks, so nothing rebuilds (and, after
0367, the current runtime fingerprint); the retired columns are gone.
The create routes reject the retired fields with a 422 ``ApiErrorBody``.
"""

from __future__ import annotations

import asyncio
import json
import math
from pathlib import Path
from typing import Any
import uuid

from alembic.config import Config
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core._migration_imports import migration_imports
from agentflow_core.app.asgi import app
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.knowledge.kb_persistence import build_kb_cache_fingerprint
from agentflow_core.knowledge.knowledge_base import KnowledgeBase

with migration_imports():
    from agentflow_core.migrations import kb_cache_fingerprint_v1
from tests.fixtures.legacy_kb_rows import DEFAULT_EMBEDDING_MODEL, insert_legacy_kb, legacy_config, legacy_fingerprint
from tests.fixtures.principals import authenticated_principal_fixture
from tests.fixtures.vector_store import ranked_chunks

pytestmark = [pytest.mark.integration, pytest.mark.database]

_REVISION = "0366_kb_fixed_vector_fields"
_BEFORE = "0365_kb_documents_fixed_schema"
_ROOT = Path(__file__).resolve().parents[2]
_DIM = 1536
_FIXED = ("title", "description", "context")
_STALE = "e" * 64


def _alembic(tenant: str) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "agentflow_core" / "migrations"))
    config.attributes["database_url"] = (
        TenantProvisioner()._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )
    return config


async def _migrate(tenant: str, action: str, revision: str) -> None:
    from tests.fixtures.migration_operations import apply_revision_operation

    url = _alembic(tenant).attributes["database_url"]
    if revision == "head":
        revisions = (
            "0367_kb_exact_settings",
            "0368_strip_kb_chunk_numbering_keys",
            "0380_drop_kb_query_processor_config",
            # Copies each raw-inserted row's build fingerprint into the typed column the staleness check reads.
            "0489_kb_chunk_embedding_space_fill",
        )
        if action == "downgrade":
            revisions = tuple(reversed(revisions))
    elif action == "downgrade":
        revisions = ("0367_kb_exact_settings", _REVISION)
    else:
        revisions = (_REVISION,)
    for target in revisions:
        await asyncio.to_thread(apply_revision_operation, url, target, action)


async def _sql(statement: str, params: dict[str, Any] | None = None) -> list[sa.Row]:
    async with get_async_session() as session, session.begin():
        result = await session.execute(sa.text(statement), params or {})
        return list(result.all()) if result.returns_rows else []


def _unit(seed: int) -> list[float]:
    vector = [math.sin(seed * 12.9898 + index * 78.233) for index in range(_DIM)]
    norm = math.sqrt(sum(value * value for value in vector))
    return [value / norm for value in vector]


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(value) for value in vector) + "]"


async def _vector_columns() -> set[str]:
    rows = await _sql(
        "SELECT a.attname FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid "
        "WHERE a.attrelid = 'kb_documents'::regclass AND a.attnum > 0 AND NOT a.attisdropped AND t.typname = 'vector'"
    )
    return {row.attname for row in rows}


async def _runtime_schema_before_0366() -> None:
    """The ``kb_documents`` vector columns a tenant had before 0366: one per field a KB configured."""
    for field in _FIXED:
        await _sql(f"DROP INDEX IF EXISTS idx_kb_documents_{field}_hnsw")
        await _sql(f"ALTER TABLE kb_documents DROP COLUMN IF EXISTS {field}_embedding")
    for field in ("title", "section_title", "summary", "department"):
        await _sql(f"ALTER TABLE kb_documents ADD COLUMN {field}_embedding vector(1536)")
        await _sql(
            f"CREATE INDEX idx_kb_documents_{field}_hnsw ON kb_documents "
            f"USING hnsw ({field}_embedding vector_cosine_ops) WITH (m = 24, ef_construction = 200)"
        )


async def _stored_kb(
    tenant: str,
    *,
    fields: list[str],
    alphas: dict[str, float],
    loaded_fields: list[str],
    loaded_alphas: dict[str, float],
    fingerprint: str | None = None,
) -> tuple[str, str]:
    """A KB row stored with ``fields``/``alphas`` and the fingerprint the runtime computed while it loaded them as
    ``loaded_fields``/``loaded_alphas``. Returns the KB id and that fingerprint."""
    base = legacy_config(tenant=tenant, default_title_alpha=0.3)
    with migration_imports():
        stored_fingerprint = fingerprint or kb_cache_fingerprint_v1.fingerprint_of(
            {
                **kb_cache_fingerprint_v1.payload(base, {}, DEFAULT_EMBEDDING_MODEL),
                "multi_vector_fields": loaded_fields,
                "default_field_alphas": loaded_alphas,
            }
        )
    kb_id = await insert_legacy_kb(
        {**base, "multi_vector_fields": fields, "default_field_alphas": alphas, "cache_fingerprint": stored_fingerprint}
    )
    return kb_id, stored_fingerprint


async def _chunk(
    kb_id: str, index: int, body: list[float], fingerprint: str, vectors: dict[str, list[float]] | None = None
) -> str:
    columns = dict(vectors or {})
    chunk_id = f"{kb_id}:doc:{index}"
    document_id = f"doc-{index}"
    s3_key = f"knowledge_bases/{kb_id}/{document_id}.md"
    source_text = {"processing_fingerprint": fingerprint, "document_id": document_id}
    await _sql(
        "INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, embedding, "
        f"embedding_model, source_file, s3_key, file_hash{''.join(f', {name}_embedding' for name in columns)}) "
        "VALUES (:id, :kb_id, :document_id, 0, :content, CAST(:metadata AS jsonb), "
        "CAST(:body AS vector), :embedding_model, "
        f":source_file, :s3_key, :file_hash{''.join(f', CAST(:{name} AS vector)' for name in columns)})",
        {
            "id": chunk_id,
            "kb_id": kb_id,
            "document_id": document_id,
            "content": f"chunk {index}",
            "metadata": json.dumps({"kb_cache_fingerprint": fingerprint, "kb_source_text": source_text}),
            "body": _literal(body),
            "embedding_model": DEFAULT_EMBEDDING_MODEL,
            "source_file": s3_key,
            "s3_key": s3_key,
            "file_hash": "0" * 64,
            **{name: _literal(vector) for name, vector in columns.items()},
        },
    )
    await _sql(
        "INSERT INTO kb_source_files (kb_id, document_id, object_key, source_file, state, generation, "
        "processing_fingerprint) "
        "VALUES (:kb_id, :document_id, :s3_key, :s3_key, 'indexed', gen_random_uuid(), :fingerprint)",
        {"kb_id": kb_id, "document_id": document_id, "s3_key": s3_key, "fingerprint": fingerprint},
    )
    return chunk_id


async def _config(kb_id: str) -> dict[str, Any]:
    return (await _sql("SELECT config FROM knowledge_bases WHERE id = :id", {"id": kb_id}))[0].config


async def _stored_fingerprints(kb_id: str) -> set[str]:
    rows = await _sql(
        "SELECT chunk_metadata->>'kb_cache_fingerprint' AS f FROM kb_documents WHERE kb_id = :id "
        "UNION SELECT chunk_metadata->'kb_source_text'->>'processing_fingerprint' FROM kb_documents WHERE kb_id = :id "
        "UNION SELECT processing_fingerprint FROM kb_source_files WHERE kb_id = :id "
        "UNION SELECT config->>'cache_fingerprint' FROM knowledge_bases WHERE id = :id",
        {"id": kb_id},
    )
    return {row.f for row in rows}


async def _loaded_fingerprint(kb_id: str) -> str:
    """The fingerprint the 0366-era runtime computes for the KB's stored config; its chunks must carry it."""
    rows = await _sql("SELECT config, extra_metadata FROM knowledge_bases WHERE id = :id", {"id": kb_id})
    expected = legacy_fingerprint(rows[0].config, DEFAULT_EMBEDDING_MODEL, rows[0].extra_metadata)
    chunk_fingerprints = await _sql(
        "SELECT DISTINCT chunk_metadata->>'kb_cache_fingerprint' AS f FROM kb_documents WHERE kb_id = :id",
        {"id": kb_id},
    )
    assert {row.f for row in chunk_fingerprints} == {expected}
    return expected


async def test_upgrade_folds_section_title_into_title_and_keeps_every_index_current(processing_tenant):
    await _migrate(processing_tenant, "downgrade", _BEFORE)
    await _runtime_schema_before_0366()

    # Indexed its titles under section_title only; summary was configured but never had a vector.
    sectioned, sectioned_fp = await _stored_kb(
        processing_tenant,
        fields=["section_title", "summary"],
        alphas={"section_title": 0.2, "summary": 0.15},
        loaded_fields=["section_title", "summary"],
        loaded_alphas={"section_title": 0.2, "summary": 0.15},
    )
    title_hit = await _chunk(sectioned, 0, _unit(1), sectioned_fp, {"section_title": _unit(100)})
    await _chunk(sectioned, 1, _unit(2), sectioned_fp, {"section_title": _unit(200)})
    # Configured both: titles went to title_embedding and section_title_embedding stayed empty.
    both, both_fp = await _stored_kb(
        processing_tenant,
        fields=["title", "section_title"],
        alphas={"title": 0.25, "section_title": 0.2},
        loaded_fields=["title", "section_title"],
        loaded_alphas={"title": 0.25, "section_title": 0.2},
    )
    await _chunk(both, 0, _unit(3), both_fp, {"title": _unit(300)})
    # A KB-defined field with its own runtime column.
    custom, custom_fp = await _stored_kb(
        processing_tenant,
        fields=["department", "description"],
        alphas={"description": 0.05},
        loaded_fields=["department", "description"],
        loaded_alphas={"description": 0.05},
    )
    await _chunk(custom, 0, _unit(4), custom_fp, {"department": _unit(400)})
    # Its stored fingerprint was already stale before the upgrade.
    stale, _ = await _stored_kb(
        processing_tenant,
        fields=["summary"],
        alphas={"summary": 0.05},
        loaded_fields=["summary"],
        loaded_alphas={"summary": 0.05},
        fingerprint=_STALE,
    )
    await _chunk(stale, 0, _unit(5), _STALE)
    # Already within the fixed set.
    clean, clean_fp = await _stored_kb(
        processing_tenant,
        fields=["title", "description"],
        alphas={"title": 0.3, "description": 0.1},
        loaded_fields=["title", "description"],
        loaded_alphas={"title": 0.3, "description": 0.1},
    )
    await _chunk(clean, 0, _unit(6), clean_fp, {"title": _unit(600)})
    clean_before = await _config(clean)

    await _migrate(processing_tenant, "upgrade", _REVISION)

    assert await _vector_columns() == {"embedding", *(f"{field}_embedding" for field in _FIXED)}
    indexes = await _sql(
        "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
        "WHERE c.relname LIKE 'idx_kb_documents_%_hnsw'"
    )
    assert {row.relname: row.indisvalid for row in indexes} == {
        "idx_kb_documents_emb_hnsw": True,
        **{f"idx_kb_documents_{field}_hnsw": True for field in _FIXED},
    }

    sectioned_config = await _config(sectioned)
    assert (sectioned_config["multi_vector_fields"], sectioned_config["default_field_alphas"]) == (
        ["title"],
        {"title": 0.2},
    )
    both_config = await _config(both)
    assert (both_config["multi_vector_fields"], both_config["default_field_alphas"]) == (["title"], {"title": 0.25})
    custom_config = await _config(custom)
    assert (custom_config["multi_vector_fields"], custom_config["default_field_alphas"]) == (
        ["description"],
        {"description": 0.05},
    )
    assert (await _config(clean)) == clean_before

    for kb_id, before in ((sectioned, sectioned_fp), (both, both_fp), (custom, custom_fp)):
        expected = await _loaded_fingerprint(kb_id)
        assert expected != before
        assert await _stored_fingerprints(kb_id) == {expected}
    assert await _loaded_fingerprint(clean) == clean_fp
    assert await _stored_fingerprints(stale) == {_STALE}

    titles = await _sql(
        "SELECT kb_id::text AS kb_id, count(*) AS n FROM kb_documents WHERE title_embedding IS NOT NULL GROUP BY 1"
    )
    assert {row.kb_id: row.n for row in titles} == {sectioned: 2, both: 1, clean: 1}

    await _migrate(processing_tenant, "upgrade", "head")

    kb = await KnowledgeBase.load_from_database(sectioned)
    assert kb is not None
    assert await kb.vector_db.cache_fingerprints() == {build_kb_cache_fingerprint(kb)}
    results = await ranked_chunks(
        kb.vector_db,
        search_type="semantic",
        query_embedding=_unit(100),
        top_k=2,
        title_alpha=kb.default_title_alpha,
        field_alphas=kb.default_field_alphas,
    )
    assert [document.id for document, _ in results][0] == title_hit
    # Body 0.5, the title channel 0.3 and the title field weight 0.2, both on title_embedding.
    assert float(results[0][1]) == pytest.approx(0.5 * _cosine(_unit(100), _unit(1)) + 0.5, abs=1e-5)


@pytest.fixture
def create_client(app_dependency_overrides, processing_tenant):
    async def _current_user():
        return authenticated_principal_fixture(
            user_id=f"vector-fields-{uuid.uuid4().hex[:8]}",
            tenant_name=processing_tenant,
            token_scopes=("agentflow:admin",),
        )

    app_dependency_overrides[get_current_user] = _current_user
    yield httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver/api/v1")


@pytest.mark.parametrize(
    ("form_field", "value", "unknown"),
    [
        ("multi_vector_fields", '["title","summary"]', ["summary"]),
        ("multi_vector_fields", '["section_title"]', ["section_title"]),
        ("default_field_alphas", '{"summary": 0.2}', ["summary"]),
    ],
)
async def test_create_rejects_retired_vector_fields(create_client, form_field, value, unknown):
    async with create_client as client:
        response = await client.post(
            "/knowledge-bases",
            files=[("files", ("doc.txt", b"hello world", "text/plain"))],
            data={"name": f"vector-fields-{uuid.uuid4().hex[:8]}", "description": "test", form_field: value},
        )
    assert response.status_code == 422, response.text
    assert response.json() == {
        "request_id": response.headers["X-Request-ID"],
        "code": "knowledge_base_vector_field_invalid",
        "message": f"{form_field} may only name the vector fields title, description, context.",
        "details": {"field": form_field, "unknown": unknown, "allowed": list(_FIXED)},
        "detail": {
            "code": "knowledge_base_vector_field_invalid",
            "error_code": "knowledge_base_vector_field_invalid",
            "message": f"{form_field} may only name the vector fields title, description, context.",
            "field": form_field,
            "unknown": unknown,
            "allowed": list(_FIXED),
        },
    }

"""Revisions 0499-0500 make ``kb_documents.embedding_model`` NOT NULL while a release that omits it still writes.

The test steps a migrated tenant database back to 0498 and writes chunks the way a release before 0488 does (no
``embedding_model`` or ``kb_cache_fingerprint`` columns), before and after each revision, through the real Alembic
operations. A chunk written before the trigger gets its model from 0500 before the column becomes NOT NULL; chunks
written after 0499, including after the column becomes NOT NULL, take the KB's model on insert (neither revision fills
``kb_cache_fingerprint``); a model the writer sets is kept. The downgrade removes the trigger and the constraint.
"""

from __future__ import annotations

import asyncio
import json

import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from tests.fixtures.legacy_kb_rows import insert_legacy_kb, legacy_config
from tests.fixtures.migration_operations import apply_revision_operation

pytestmark = [pytest.mark.integration, pytest.mark.database]

_STEPS = ("0499_kb_chunk_embedding_model_fill_trigger", "0500_kb_chunk_embedding_model_required")
# Not the writers' default model, so a filled value is visibly the KB's.
_KB_MODEL = "openai/text-embedding-3-large"
_WRITER_MODEL = "openai/text-embedding-3-small"
_FINGERPRINT = "f" * 64
_VECTOR = "[" + ",".join(["0.01"] * 1536) + "]"


async def _migrate(tenant: str, revision: str, action: str) -> None:
    url = (
        TenantProvisioner()._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )
    await asyncio.to_thread(apply_revision_operation, url, revision, action)  # type: ignore[arg-type]


async def _sql(statement: str, params: dict[str, object] | None = None) -> list[sa.Row]:
    async with get_async_session() as session, session.begin():
        result = await session.execute(sa.text(statement), params or {})
        return list(result.all()) if result.returns_rows else []


async def _write_chunk(kb_id: str, document_id: str, *, embedding_model: str | None = None) -> None:
    """A chunk as a release before 0488 writes it, or with ``embedding_model`` as the current writer sets it."""
    columns = "id, kb_id, document_id, chunk_index, content, chunk_metadata, embedding, source_file, s3_key, file_hash"
    values = (
        ":id, :kb_id, :document_id, 0, 'chunk', CAST(:metadata AS jsonb), CAST(:embedding AS vector), "
        ":s3_key, :s3_key, :file_hash"
    )
    params: dict[str, object] = {
        "id": f"{kb_id}:{document_id}:0",
        "kb_id": kb_id,
        "document_id": document_id,
        "metadata": json.dumps({"document_id": document_id, "kb_cache_fingerprint": _FINGERPRINT}),
        "embedding": _VECTOR,
        "s3_key": f"knowledge_bases/{kb_id}/{document_id}.md",
        "file_hash": "0" * 64,
    }
    if embedding_model is not None:
        columns += ", embedding_model"
        values += ", :embedding_model"
        params["embedding_model"] = embedding_model
    await _sql(f"INSERT INTO kb_documents ({columns}) VALUES ({values})", params)


async def _stored(kb_id: str) -> dict[str, tuple[str | None, str | None]]:
    rows = await _sql(
        "SELECT document_id, embedding_model, kb_cache_fingerprint FROM kb_documents WHERE kb_id = :kb_id",
        {"kb_id": kb_id},
    )
    return {row.document_id: (row.embedding_model, row.kb_cache_fingerprint) for row in rows}


async def _schema() -> tuple[str, bool]:
    nullable = await _sql(
        "SELECT is_nullable FROM information_schema.columns "
        "WHERE table_name = 'kb_documents' AND column_name = 'embedding_model'"
    )
    trigger = await _sql(
        "SELECT 1 FROM pg_trigger WHERE tgrelid = 'kb_documents'::regclass "
        "AND tgname = 'kb_documents_fill_embedding_space'"
    )
    check = await _sql("SELECT 1 FROM pg_constraint WHERE conname = 'ck_kb_documents_embedding_model_present'")
    assert not check, "0500 leaves its temporary NOT NULL check behind"
    return nullable[0].is_nullable, bool(trigger)


async def test_chunks_from_a_release_without_the_column_survive_the_contract_step(processing_tenant):
    for revision in reversed(_STEPS):
        await _migrate(processing_tenant, revision, "downgrade")
    assert await _schema() == ("YES", False)
    kb_id = await insert_legacy_kb(legacy_config(embedding_model=_KB_MODEL))

    await _write_chunk(kb_id, "before-trigger")
    assert (await _stored(kb_id))["before-trigger"] == (None, None)

    await _migrate(processing_tenant, _STEPS[0], "upgrade")
    await _write_chunk(kb_id, "after-trigger")
    await _write_chunk(kb_id, "current-writer", embedding_model=_WRITER_MODEL)
    stored = await _stored(kb_id)
    assert stored["after-trigger"] == (_KB_MODEL, None)
    assert stored["current-writer"] == (_WRITER_MODEL, None)
    assert stored["before-trigger"] == (None, None)

    await _migrate(processing_tenant, _STEPS[1], "upgrade")
    assert (await _stored(kb_id))["before-trigger"] == (_KB_MODEL, None)
    assert await _schema() == ("NO", True)
    await _write_chunk(kb_id, "after-not-null")
    assert (await _stored(kb_id))["after-not-null"] == (_KB_MODEL, None)

    for revision in reversed(_STEPS):
        await _migrate(processing_tenant, revision, "downgrade")
    assert await _schema() == ("YES", False)
    for revision in _STEPS:
        await _migrate(processing_tenant, revision, "upgrade")
    assert await _schema() == ("NO", True)

"""Revisions 0489 and 0500 back-fill a tenant that still holds chunks without a source-object key.

``0133`` added ``ck_kb_documents_source_object_key`` ``NOT VALID``, so chunks written before it may have a NULL, empty
or untrimmed ``s3_key``, and PostgreSQL rejects any ``UPDATE`` of such a row. On dev-next on 2026-12-10, one such
chunk stopped ``0489`` and held the deploy in maintenance. The test steps a migrated tenant back to before ``0489``,
writes these chunks the way a pre-0133 release did, and runs the real revision operations: every chunk is filled,
the unkeyed chunks are kept with their ``s3_key`` unchanged, and the check is back, still ``NOT VALID``.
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

_FILL = "0489_kb_chunk_embedding_space_fill"
_TRIGGER = "0499_kb_chunk_embedding_model_fill_trigger"
_REQUIRED = "0500_kb_chunk_embedding_model_required"
_CHECK = "ck_kb_documents_source_object_key"
_KB_MODEL = "openai/text-embedding-3-large"
_FINGERPRINT = "f" * 64
_VECTOR = "[" + ",".join(["0.01"] * 1536) + "]"
# document_id -> s3_key: one keyed chunk, and the three ways a pre-0133 chunk fails the check.
_KEYS: dict[str, str | None] = {
    "keyed": "knowledge_bases/kb/keyed.md",
    "null-key": None,
    "empty-key": "",
    "untrimmed-key": " knowledge_bases/kb/untrimmed.md ",
}


async def _migrate(tenant: str, revision: str, action: str) -> None:
    url = (
        TenantProvisioner()._build_connection_url(tenant, drivername="postgresql").render_as_string(hide_password=False)
    )
    await asyncio.to_thread(apply_revision_operation, url, revision, action)  # type: ignore[arg-type]


async def _sql(statement: str, params: dict[str, object] | None = None) -> list[sa.Row]:
    async with get_async_session() as session, session.begin():
        result = await session.execute(sa.text(statement), params or {})
        return list(result.all()) if result.returns_rows else []


async def _write_chunks(kb_id: str) -> None:
    """Chunks as a release before 0133 wrote them: the check is lifted for the insert, as it did not exist then."""
    async with get_async_session() as session, session.begin():
        await session.execute(sa.text(f"ALTER TABLE kb_documents DROP CONSTRAINT {_CHECK}"))
        for document_id, s3_key in _KEYS.items():
            await session.execute(
                sa.text(
                    "INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, "
                    "embedding, source_file, s3_key, file_hash) VALUES (:id, :kb_id, :document_id, 0, 'chunk', "
                    "CAST(:metadata AS jsonb), CAST(:embedding AS vector), :source_file, :s3_key, :file_hash)"
                ),
                {
                    "id": f"{kb_id}:{document_id}:0",
                    "kb_id": kb_id,
                    "document_id": document_id,
                    "metadata": json.dumps({"document_id": document_id, "kb_cache_fingerprint": _FINGERPRINT}),
                    "embedding": _VECTOR,
                    "source_file": f"{document_id}.md",
                    "s3_key": s3_key,
                    "file_hash": "0" * 64,
                },
            )
        await session.execute(
            sa.text(
                f"ALTER TABLE kb_documents ADD CONSTRAINT {_CHECK} "
                "CHECK (s3_key IS NOT NULL AND s3_key <> '' AND btrim(s3_key) = s3_key) NOT VALID"
            )
        )


async def _stored(kb_id: str) -> dict[str, tuple[str | None, str | None, str | None]]:
    rows = await _sql(
        "SELECT document_id, s3_key, embedding_model, kb_cache_fingerprint FROM kb_documents WHERE kb_id = :kb_id",
        {"kb_id": kb_id},
    )
    return {row.document_id: (row.s3_key, row.embedding_model, row.kb_cache_fingerprint) for row in rows}


async def _check_validated() -> bool | None:
    """``None`` when the check is missing, else whether it is validated."""
    rows = await _sql(
        "SELECT convalidated FROM pg_constraint WHERE conname = :name AND conrelid = 'kb_documents'::regclass",
        {"name": _CHECK},
    )
    return rows[0].convalidated if rows else None


async def test_unkeyed_chunks_are_filled_and_kept_by_0489_and_0500(processing_tenant):
    for revision in (_REQUIRED, _TRIGGER, _FILL):
        await _migrate(processing_tenant, revision, "downgrade")
    kb_id = await insert_legacy_kb(legacy_config(embedding_model=_KB_MODEL))
    try:
        await _write_chunks(kb_id)
        assert {doc: values[1:] for doc, values in (await _stored(kb_id)).items()} == dict.fromkeys(_KEYS, (None, None))

        await _migrate(processing_tenant, _FILL, "upgrade")
        assert await _stored(kb_id) == {doc: (key, _KB_MODEL, _FINGERPRINT) for doc, key in _KEYS.items()}
        assert await _check_validated() is False

        # A rerun finds nothing left to fill, and the downgrade clears every chunk, keyed or not.
        await _migrate(processing_tenant, _FILL, "upgrade")
        await _migrate(processing_tenant, _FILL, "downgrade")
        assert await _stored(kb_id) == {doc: (key, None, None) for doc, key in _KEYS.items()}
        assert await _check_validated() is False

        # 0500 on its own: chunks 0489 never filled, so its refill must reach the unkeyed ones too.
        await _migrate(processing_tenant, _TRIGGER, "upgrade")
        await _migrate(processing_tenant, _REQUIRED, "upgrade")
        assert await _stored(kb_id) == {doc: (key, _KB_MODEL, None) for doc, key in _KEYS.items()}
        nullable = await _sql(
            "SELECT is_nullable FROM information_schema.columns "
            "WHERE table_name = 'kb_documents' AND column_name = 'embedding_model'"
        )
        assert nullable[0].is_nullable == "NO"
        assert await _check_validated() is False

        # The check still guards new writes.
        with pytest.raises(sa.exc.IntegrityError, match=_CHECK):
            await _sql(
                "UPDATE kb_documents SET s3_key = NULL WHERE id = :id",
                {"id": f"{kb_id}:keyed:0"},
            )
    finally:
        # Unkeyed rows would break later tests' updates of this shared tenant table.
        await _sql("DELETE FROM knowledge_bases WHERE id = :kb_id", {"kb_id": kb_id})
        await _migrate(processing_tenant, _FILL, "upgrade")

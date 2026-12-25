"""Tenant-scoped integrity audit for persisted knowledge-base source objects."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from botocore.exceptions import BotoCoreError, ClientError
import sqlalchemy as sa

from agentflow_core.database.connection import get_database
from agentflow_core.storage.s3_service import get_s3_service, is_s3_object_missing_error
from agentflow_core.storage.source_keys import (
    InvalidKBSourceObjectKeyError,
    validate_kb_source_object_key,
)
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.db_session import session_scope

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

KBSourceObjectAuditStatus = Literal[
    "ok",
    "missing_key",
    "invalid_key",
    "inconsistent_keys",
    "missing_object",
    "storage_unavailable",
]
KBSourceObjectRepairAction = Literal["none", "refresh", "reingest", "retry_audit"]


@dataclass(frozen=True)
class KBSourceObjectAuditRecord:
    """Integrity status for one indexed source document."""

    kb_id: str
    document_id: str
    source_file: str
    source_type: str
    s3_key: str | None
    status: KBSourceObjectAuditStatus
    repair_action: KBSourceObjectRepairAction


@dataclass(frozen=True)
class _PersistedDocumentSource:
    kb_id: str
    document_id: str
    source_file: str
    source_type: str
    s3_key: str | None
    source_key_variants: int


def _repair_action(source_type: str, status: KBSourceObjectAuditStatus) -> KBSourceObjectRepairAction:
    if status == "ok":
        return "none"
    if status == "storage_unavailable":
        return "retry_audit"
    if source_type == "website":
        return "refresh"
    return "reingest"


async def _load_source_page(
    *,
    after_kb_id: str | None,
    after_document_id: str | None,
    limit: int,
    session: AsyncSession | None = None,
) -> list[_PersistedDocumentSource]:
    db = await get_database()
    async with session_scope(db, session) as scoped:
        result = await scoped.execute(
            sa.text(
                """
                SELECT d.kb_id::text AS kb_id,
                       d.document_id,
                       MIN(d.source_file) AS source_file,
                       MIN(d.s3_key) AS s3_key,
                       COUNT(DISTINCT d.s3_key)
                           + CASE WHEN BOOL_OR(d.s3_key IS NULL) THEN 1 ELSE 0 END AS source_key_variants,
                       COALESCE(k.config->>'source_type', '') AS source_type
                FROM kb_documents AS d
                JOIN knowledge_bases AS k ON k.id = d.kb_id
                WHERE (
                    CAST(:after_kb_id AS uuid) IS NULL
                    OR d.kb_id > CAST(:after_kb_id AS uuid)
                    OR (d.kb_id = CAST(:after_kb_id AS uuid) AND d.document_id > :after_document_id)
                )
                GROUP BY d.kb_id, d.document_id, k.config->>'source_type'
                ORDER BY d.kb_id, d.document_id
                LIMIT :limit
                """
            ),
            {
                "after_kb_id": after_kb_id,
                "after_document_id": after_document_id,
                "limit": limit,
            },
        )
        rows = result.mappings().all()

    return [
        _PersistedDocumentSource(
            kb_id=str(row["kb_id"]),
            document_id=str(row["document_id"]),
            source_file=str(row["source_file"]),
            source_type=str(row["source_type"]),
            s3_key=row["s3_key"] if isinstance(row["s3_key"], str) else None,
            source_key_variants=int(row["source_key_variants"]),
        )
        for row in rows
    ]


async def _inspect_source(source: _PersistedDocumentSource, *, tenant_id: str) -> KBSourceObjectAuditRecord:
    status: KBSourceObjectAuditStatus
    if source.source_key_variants != 1:
        status = "inconsistent_keys"
    else:
        try:
            source_key = validate_kb_source_object_key(source.s3_key, kb_id=source.kb_id)
        except InvalidKBSourceObjectKeyError:
            # Fabricated pre-upload keys (URL-/path-shaped) — detect without HeadObject.
            status = "invalid_key"
        except ValueError:
            status = "missing_key"
        else:
            try:
                await get_s3_service(tenant_id).get_file_metadata(source_key)
            except ClientError as exc:
                status = "missing_object" if is_s3_object_missing_error(exc) else "storage_unavailable"
            except (BotoCoreError, ConnectionError, TimeoutError, OSError):
                status = "storage_unavailable"
            else:
                status = "ok"

    return KBSourceObjectAuditRecord(
        kb_id=source.kb_id,
        document_id=source.document_id,
        source_file=source.source_file,
        source_type=source.source_type,
        s3_key=source.s3_key,
        status=status,
        repair_action=_repair_action(source.source_type, status),
    )


async def audit_kb_source_objects(
    *,
    tenant_id: str,
    batch_size: int = 200,
    concurrency: int = 10,
) -> AsyncIterator[KBSourceObjectAuditRecord]:
    """Yield the source-object status of every indexed document in one tenant."""
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 1000:
        raise ValueError("batch_size must be an integer from 1 through 1000")
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 50:
        raise ValueError("concurrency must be an integer from 1 through 50")

    after_kb_id: str | None = None
    after_document_id: str | None = None

    async def inspect(source: _PersistedDocumentSource) -> KBSourceObjectAuditRecord:
        return await _inspect_source(source, tenant_id=tenant_id)

    while True:
        page = await _load_source_page(
            after_kb_id=after_kb_id,
            after_document_id=after_document_id,
            limit=batch_size,
        )
        if not page:
            return
        for record in await bounded_gather(*(inspect(source) for source in page), max_concurrent=concurrency):
            yield record
        last = page[-1]
        after_kb_id = last.kb_id
        after_document_id = last.document_id

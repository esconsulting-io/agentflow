"""Admit exact-key cleanup before the source chunks disappear."""

from typing import Any
from uuid import UUID, uuid4

from agentflow_core.job_admission import JobMetadata, create_maintenance_job_on_connection
from agentflow_core.storage.source_keys import validate_kb_source_object_key

KB_OBJECT_PURGE_OPERATION = "kb_object_purge"


async def request_object_purge_on_connection(
    connection: Any, *, kb_id: str, object_keys: list[str], removed_document_ids: list[str]
) -> list[str]:
    """The caller owns the KB/source lock and transaction; no SDK I/O happens here."""
    identity = UUID(kb_id)
    if str(identity) != kb_id:
        raise ValueError("Object deletion requires the canonical KB identifier")
    selected = list(dict.fromkeys(object_keys))
    if not selected:
        return []
    for key in selected:
        validate_kb_source_object_key(key, kb_id=str(kb_id))
    created_at = await connection.fetchval("SELECT created_at FROM knowledge_bases WHERE id=$1 FOR UPDATE", identity)
    if created_at is None:
        raise ValueError("Knowledge base disappeared before object deletion admission")
    retained = await connection.fetch(
        "SELECT DISTINCT s3_key AS object_key FROM kb_documents WHERE kb_id=$1 AND s3_key=ANY($2::text[]) "
        "AND NOT (document_id=ANY($3::text[])) UNION "
        "SELECT chunk_metadata #>> '{kb_source_text,object_key}' AS object_key FROM kb_documents "
        "WHERE kb_id=$1 AND chunk_metadata #>> '{kb_source_text,object_key}'=ANY($2::text[]) "
        "AND NOT (document_id=ANY($3::text[])) UNION SELECT object_key FROM kb_source_files "
        "WHERE kb_id=$1 AND object_key=ANY($2::text[]) AND state<>'removed' UNION "
        "SELECT keys.object_key FROM knowledge_base_object_deletions d "
        "CROSS JOIN LATERAL unnest(d.object_keys) keys(object_key) "
        "WHERE d.kb_id=$1 AND d.completed_at IS NULL AND d.object_keys && $2::text[] "
        "AND keys.object_key=ANY($2::text[])",
        identity,
        selected,
        removed_document_ids,
    )
    retained_keys = {row["object_key"] for row in retained}
    pending = [key for key in selected if key not in retained_keys]
    receipt_ids = []
    for start in range(0, len(pending), 1000):
        deletion_id = uuid4()
        job_id = f"kb_objects_purge_{deletion_id.hex}"
        await create_maintenance_job_on_connection(
            connection,
            job_id=job_id,
            metadata=JobMetadata(
                operation=KB_OBJECT_PURGE_OPERATION,
                config={"deletion_id": str(deletion_id)},
                runtime_scope_snapshot=None,
            ),
        )
        await connection.execute(
            "INSERT INTO knowledge_base_object_deletions(id,kb_id,kb_created_at,object_keys,job_id) "
            "VALUES($1,$2,$3,$4,$5)",
            deletion_id,
            identity,
            created_at,
            pending[start : start + 1000],
            job_id,
        )
        receipt_ids.append(str(deletion_id))
    return receipt_ids

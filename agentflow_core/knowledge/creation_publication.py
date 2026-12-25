"""Terminal states of a knowledge-base creation job, written in the job's own terminal transaction.

A created knowledge base stays inactive while its ``kb_reindex`` (files) or ``kb_refresh`` (website) job runs. When
the job succeeds it becomes active; when the job fails or is cancelled it is kept as an empty index whose processing
status is ``failed``, so its owner sees the failure in the management catalog and can retry or delete it. Creation
never assigns the new knowledge base to an agent.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.knowledge.processing_status import with_processing_status
from agentflow_core.security.redaction import redact_text

CREATION_JOB_CONFIG_KEY = "creation"


def is_creation_job(config: dict[str, Any]) -> bool:
    """Whether a KB job's config marks it as the job that creates its knowledge base."""
    flag = config.get(CREATION_JOB_CONFIG_KEY)
    if flag is None:
        return False
    if type(flag) is not bool:
        raise ValueError("KB job creation flag must be a boolean")
    return flag


async def _lock_unpublished(session: AsyncSession, kb_id: str) -> Any:
    return (
        await session.execute(
            sa.text(
                "SELECT config, published_at IS NOT NULL AS published, source_index_empty, "
                "EXISTS (SELECT 1 FROM kb_documents d WHERE d.kb_id = knowledge_bases.id) AS has_chunks "
                "FROM knowledge_bases WHERE id = CAST(:kb_id AS uuid) FOR UPDATE"
            ),
            {"kb_id": kb_id},
        )
    ).one_or_none()


async def _write_terminal_row(
    session: AsyncSession, kb_id: str, *, published: bool, source_config: dict[str, Any]
) -> None:
    # Publication never touches archived_at: a retired system KB stays retired whatever its index does.
    await session.execute(
        sa.text(
            "UPDATE knowledge_bases SET published_at = CASE WHEN :published THEN CURRENT_TIMESTAMP END, "
            "source_index_empty = NOT :published, "
            "config = jsonb_set(config, '{source_config}', CAST(:source_config AS jsonb), true), "
            "updated_at = CURRENT_TIMESTAMP WHERE id = CAST(:kb_id AS uuid)"
        ),
        {"kb_id": kb_id, "published": published, "source_config": json.dumps(source_config)},
    )


async def publish_created_knowledge_base_in_session(
    session: AsyncSession, *, kb_id: str, source_config: dict[str, Any]
) -> bool:
    """Activate a built creation with its final ``source_config``; ``False`` when it has no searchable chunks.

    The caller holds the creation job's claim and commits this with the job's completion.
    """
    row = await _lock_unpublished(session, kb_id)
    if row is None:
        raise ValueError(f"Knowledge base '{kb_id}' was removed before its creation could publish")
    if row.published or row.source_index_empty:
        raise ValueError(f"Knowledge base '{kb_id}' creation was already terminalized")
    if not row.has_chunks:
        return False
    await _write_terminal_row(session, kb_id, published=True, source_config=source_config)
    return True


async def fail_created_knowledge_base_in_session(session: AsyncSession, *, kb_id: str, error: str) -> None:
    """Keep a failed or cancelled creation as a visible empty index carrying its failure.

    A website creation records the error and requires a refresh; a file creation's per-file errors live on its
    retained sources, which its owner can retry. A creation that was deleted or already terminalized is unchanged.
    """
    row = await _lock_unpublished(session, kb_id)
    if row is None or row.published or row.source_index_empty:
        return
    source_config = with_processing_status(copy.deepcopy(row.config.get("source_config") or {}), "failed")
    if row.config.get("source_type") == "website":
        website_config = dict(source_config.get("website") or {})
        website_config["processing_error"] = redact_text(error)[:1000]
        website_config["needs_refresh"] = True
        source_config["website"] = website_config
    await _write_terminal_row(session, kb_id, published=False, source_config=source_config)

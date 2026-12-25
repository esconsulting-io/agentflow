"""Knowledge-base reindex state: the single writer of ``needs_reindex`` and of a rebuild's published state."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import asyncpg
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from agentflow_core.knowledge.kb_persistence import ConfigPath

NEEDS_REINDEX_PATH: ConfigPath = ("source_config", "needs_reindex")


def reindex_required_change() -> dict[ConfigPath, object]:
    """The config change that flags one KB for reindex, for a writer's targeted row update."""
    return {NEEDS_REINDEX_PATH: True}


async def publish_rebuilt_index_state(
    conn: asyncpg.Connection,
    *,
    kb_id: str,
    source_files: list[str],
    chunkless_source_files: list[str],
    built_cache_fingerprint: str | None,
) -> None:
    """Record a claimed rebuild's sources and mark the KB ready, inside the rebuild's chunk transaction.

    ``needs_reindex`` is cleared only while the stored settings fingerprint is ``built_cache_fingerprint``;
    a settings edit during the rebuild changes the fingerprint, so the flag that edit set stays.
    """
    if not built_cache_fingerprint:
        raise ValueError("A claimed rebuild must name the cache fingerprint its index was built with")
    await conn.execute(
        "UPDATE knowledge_bases SET config=jsonb_set(jsonb_set(jsonb_set("
        "CASE WHEN config->>'cache_fingerprint' = $4 THEN config #- '{source_config,needs_reindex}' "
        "ELSE config END, '{source_paths}', $2::jsonb), "
        "'{chunkless_source_paths}', $3::jsonb), '{source_config,processing_status}', "
        "'\"ready\"'::jsonb), updated_at=NOW() WHERE id=$1",
        kb_id,
        json.dumps(source_files),
        json.dumps(chunkless_source_files),
        built_cache_fingerprint,
    )


async def mark_active_knowledge_bases_need_reindex(session: AsyncSession) -> None:
    """Flag every usable (published, not retired) KB of the tenant for reindex, in the caller's transaction."""
    await session.execute(
        sa.text(
            """
            UPDATE knowledge_bases
            SET config = jsonb_set(config, '{source_config,needs_reindex}', 'true'::jsonb, true),
                updated_at = NOW()
            WHERE published_at IS NOT NULL AND archived_at IS NULL
            """
        )
    )

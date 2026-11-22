"""Test setup that rewrites an existing knowledge-base row from an in-memory instance."""

from __future__ import annotations

import json
from uuid import UUID

import sqlalchemy as sa

from framework.database.connection import get_async_session
from framework.knowledge.kb_persistence import build_kb_config_dict
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.processing_status import get_processing_status, with_processing_status


async def write_kb_row(
    kb: KnowledgeBase, *, is_active: bool | None = None, processing_status: str | None = None
) -> None:
    """Replace the row's settings, description and metadata with ``kb``'s, as a seeded fixture would hold them.

    The row keeps its processing status unless ``processing_status`` is given, and its ``is_active`` unless
    ``is_active`` is given. Production writers change only the keys they own; this seeds a scenario.
    """
    config = build_kb_config_dict(kb)
    async with get_async_session() as session:
        current = (
            await session.execute(
                sa.text("SELECT config, is_active FROM knowledge_bases WHERE id = :id FOR UPDATE"),
                {"id": UUID(kb.id)},
            )
        ).one()
        status = processing_status or get_processing_status(current.config["source_config"])
        config["source_config"] = with_processing_status(config["source_config"], status)
        await session.execute(
            sa.text(
                "UPDATE knowledge_bases SET config = CAST(:config AS jsonb), description = :description, "
                "extra_metadata = CAST(:metadata AS jsonb), is_active = :is_active, updated_at = now() "
                "WHERE id = :id"
            ),
            {
                "id": UUID(kb.id),
                "config": json.dumps(config),
                "description": kb.description,
                "metadata": json.dumps(kb.kb_metadata),
                "is_active": current.is_active if is_active is None else is_active,
            },
        )
        await session.commit()
    kb.source_config = config["source_config"]
    kb.persisted_cache_fingerprint = config["cache_fingerprint"]

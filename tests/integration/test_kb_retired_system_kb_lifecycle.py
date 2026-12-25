"""A retired system KB stays retired whatever its publication does (CQ-093 C7x).

``published_at`` is publication only and ``archived_at`` is set only when a system KB's spec stops shipping, so a
creation publishing or an index reconciling on a retired system KB moves ``published_at`` but never revives it.
"""

from __future__ import annotations

import uuid
from uuid import UUID

import pytest
import sqlalchemy as sa

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_async_session
from agentflow_core.knowledge import kb_lookup
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.creation_publication import (
    fail_created_knowledge_base_in_session,
    publish_created_knowledge_base_in_session,
)
from agentflow_core.knowledge.knowledge_base import KnowledgeBase
from agentflow_core.knowledge.system_kbs import _deactivate_stale_system_kbs
from agentflow_core.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = [pytest.mark.integration, pytest.mark.database]

_SYSTEM_KB = {"managed_by": "system_kb"}


async def _queued_system_kb(tenant: str) -> str:
    kb = make_knowledge_base(name=f"retired-system-{uuid.uuid4()}", tenant=tenant, kb_metadata=dict(_SYSTEM_KB))
    return await kb.save_to_database(published=False, processing_status="queued")


async def _retire_only(kb_id: str) -> None:
    """Run the catalog sync's retirement with every other system KB still in the spec list."""
    async with get_async_session() as session:
        others = list(
            (
                await session.execute(
                    sa.text(
                        "SELECT id::text FROM knowledge_bases "
                        """WHERE extra_metadata @> '{"managed_by": "system_kb"}'::jsonb AND id <> :id"""
                    ),
                    {"id": UUID(kb_id)},
                )
            ).scalars()
        )
        await _deactivate_stale_system_kbs(session, others or [str(uuid.uuid4())])
        await session.commit()


async def _state(kb_id: str) -> sa.Row:
    async with get_async_session() as session:
        return (
            await session.execute(
                sa.text(
                    "SELECT published_at IS NOT NULL AS published, archived_at IS NOT NULL AS archived, "
                    "is_active, source_index_empty FROM knowledge_bases WHERE id = :id"
                ),
                {"id": UUID(kb_id)},
            )
        ).one()


async def _add_chunk(kb_id: str) -> None:
    await PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=kb_id).add_document_chunks(
        document_id="retired",
        chunks=[Document(id="retired-0", content="retired chunk", metadata={})],
        embeddings=[[1.0] + [0.0] * 1535],
        file_hash="0" * 64,
        s3_key=f"knowledge_bases/{kb_id}/retired.md",
        source_file="retired.md",
    )


async def _assert_retired(kb_id: str) -> None:
    assert await kb_lookup.load_knowledge_base_for_runtime(kb_id, include_unavailable=True) is None
    assert await KnowledgeBase.load_from_database(kb_id, include_unavailable=True, include_empty=True) is None


async def test_publishing_a_retired_system_kb_leaves_it_archived(_legacy_lifecycle_database, processing_tenant):  # noqa: ARG001
    """Fails when a creation publishing on a retired system KB clears archived_at or makes it loadable."""
    kb_id = await _queued_system_kb(processing_tenant)
    await _retire_only(kb_id)
    await _add_chunk(kb_id)

    async with get_async_session() as session:
        assert await publish_created_knowledge_base_in_session(session, kb_id=kb_id, source_config={}) is True
        await session.commit()

    state = await _state(kb_id)
    assert (state.published, state.archived, state.is_active) == (True, True, False)
    await _assert_retired(kb_id)


async def test_reindexing_a_retired_system_kb_leaves_it_archived(_legacy_lifecycle_database, processing_tenant):  # noqa: ARG001
    """Fails when index reconciliation republishing a retired empty system KB clears archived_at."""
    kb_id = await _queued_system_kb(processing_tenant)
    async with get_async_session() as session:
        await fail_created_knowledge_base_in_session(session, kb_id=kb_id, error="no pages")
        await session.commit()
    await _retire_only(kb_id)
    assert (await _state(kb_id)).source_index_empty is True

    await _add_chunk(kb_id)

    state = await _state(kb_id)
    assert (state.published, state.archived, state.is_active, state.source_index_empty) == (True, True, False, False)
    await _assert_retired(kb_id)


async def test_retirement_keeps_publication_and_previous_release_writes_map_onto_it(
    _legacy_lifecycle_database, processing_tenant
):  # noqa: ARG001
    """Fails when retirement clears publication, or the expand trigger mis-maps a previous release's is_active write.

    The previous release retired a system KB with ``is_active = false`` and restored a returning one with
    ``is_active = NOT source_index_empty``; while it still runs, the trigger must archive and restore respectively.
    """
    kb_id = await _queued_system_kb(processing_tenant)
    await _add_chunk(kb_id)
    async with get_async_session() as session:
        await publish_created_knowledge_base_in_session(session, kb_id=kb_id, source_config={})
        await session.commit()
    await _retire_only(kb_id)
    state = await _state(kb_id)
    assert (state.published, state.archived, state.is_active) == (True, True, False)

    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE knowledge_bases SET is_active = NOT source_index_empty WHERE id = :id"), {"id": UUID(kb_id)}
        )
        await session.commit()
    state = await _state(kb_id)
    assert (state.published, state.archived, state.is_active) == (True, False, True)

    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE knowledge_bases SET is_active = false, source_index_empty = false WHERE id = :id"),
            {"id": UUID(kb_id)},
        )
        await session.commit()
    state = await _state(kb_id)
    assert (state.published, state.archived, state.is_active) == (True, True, False)

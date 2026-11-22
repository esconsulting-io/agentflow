"""Runtime and management KB loads read only published rows, on a real tenant database.

A runtime load (``load_knowledge_base_for_runtime``, ``KnowledgeBase.load_from_database``) returns a KB only while
its row is active and available; a management load may include an unavailable row but never an inactive one.
"""

from __future__ import annotations

from uuid import UUID

import pytest
import sqlalchemy as sa

from framework.database.connection import get_async_session
from framework.knowledge import kb_lookup
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.knowledge_bases import make_knowledge_base

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.knowledge]


async def _stored_kb(tenant: str, *, is_active: bool, available: bool) -> str:
    kb = make_knowledge_base(name=f"lookup-filter-{is_active}-{available}", tenant=tenant)
    await kb.save_to_database(is_active=is_active)
    async with get_async_session() as session:
        await session.execute(
            sa.text("UPDATE knowledge_bases SET available = :available WHERE id = :id"),
            {"available": available, "id": UUID(kb.id)},
        )
        await session.commit()
    return kb.id


async def test_runtime_and_management_loads_read_only_published_rows(processing_tenant):
    published = await _stored_kb(processing_tenant, is_active=True, available=True)
    paused = await _stored_kb(processing_tenant, is_active=True, available=False)
    inactive = await _stored_kb(processing_tenant, is_active=False, available=True)

    loaded = await KnowledgeBase.load_from_database(published)
    assert loaded is not None and loaded.id == published
    runtime = await kb_lookup.load_knowledge_base_for_runtime(published)
    assert runtime is not None and runtime.id == published

    for kb_id in (paused, inactive):
        assert await KnowledgeBase.load_from_database(kb_id) is None
        assert await kb_lookup.load_knowledge_base_for_runtime(kb_id) is None

    management = await kb_lookup.load_knowledge_base_for_runtime(paused, include_unavailable=True)
    assert management is not None and management.id == paused
    assert await kb_lookup.load_knowledge_base_for_runtime(inactive, include_unavailable=True) is None

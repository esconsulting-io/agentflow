"""Memory corrections preserve scope and pair content with its own embedding under races."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.base import MemoryContentConflict
from agentflow_core.database.connection import get_database
from agentflow_core.memory import memory_service
from agentflow_core.memory.store import MemoryStore

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_correction_rejects_a_racing_writer_and_preserves_embedding_and_provenance(monkeypatch):
    db = await get_database()
    owner = f"conditional-{uuid4().hex}"
    original_vector = [1.0] + [0.0] * 1535
    new_vector = [0.0, 1.0] + [0.0] * 1534
    expiry = datetime(2099, 1, 1, tzinfo=timezone.utc)
    original = (
        await MemoryStore(db).create_memory(
            owner,
            "agent",
            "agent-a",
            "archival",
            "Original fact",
            content_embedding=original_vector,
            content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            source_conversation_id="conv_evidence",
            valid_until=expiry,
        )
    ).memory
    embedded = []

    async def embed(contents, *, model):
        assert model == DEFAULT_EMBEDDING_MODEL
        embedded.extend(contents)
        if contents == ["Candidate during race"]:
            await MemoryStore(db).update_memory(
                owner,
                original.id,
                content="User's concurrent correction",
                content_embedding=original_vector,
                content_embedding_model=model,
                expected_updated_at=original.updated_at,
            )
        return [new_vector for _ in contents]

    async def resolve_model():
        return DEFAULT_EMBEDDING_MODEL

    monkeypatch.setattr(memory_service, "embed_memory_contents", embed)
    monkeypatch.setattr(memory_service, "resolve_memory_embedding_model", resolve_model)
    denied = await memory_service.update_memory(
        owner,
        original.id,
        content="Foreign agent",
        expected_updated_at=original.updated_at,
        requesting_agent_id="agent-b",
        enforce_agent_scope=True,
    )
    assert denied is None
    assert embedded == []
    with pytest.raises(MemoryContentConflict):
        await memory_service.update_memory(
            owner,
            original.id,
            content="Candidate during race",
            expected_updated_at=original.updated_at,
            requesting_agent_id="agent-a",
            enforce_agent_scope=True,
        )
    after_race = await MemoryStore(db).get_memory(owner, original.id)
    assert after_race.content == "User's concurrent correction"
    async with db.async_session_factory() as session:
        vector = await session.scalar(
            text("SELECT content_embedding::text FROM memories WHERE id = :id"), {"id": UUID(original.id)}
        )
    assert vector.startswith("[1,0,")
    saved = await memory_service.update_memory(
        owner,
        original.id,
        content="Corrected 東京 fact",
        expected_updated_at=after_race.updated_at,
        requesting_agent_id="agent-a",
        enforce_agent_scope=True,
    )
    assert saved.id == original.id
    assert saved.content == "Corrected 東京 fact"
    assert saved.source_conversation_id == original.source_conversation_id
    assert saved.scope == "agent" and saved.agent_id == "agent-a"
    assert saved.valid_until == expiry
    async with db.async_session_factory() as session:
        vector = await session.scalar(
            text("SELECT content_embedding::text FROM memories WHERE id = :id"), {"id": UUID(original.id)}
        )
    assert vector.startswith("[0,1,")
    recalled = await MemoryStore(db).recall_archival_memories(
        owner, "", agent_id="agent-a", limit=10, min_score=0.0, query_embedding=None, query_embedding_model=None
    )
    assert [(match.id, match.content) for match in recalled.matches] == [(original.id, saved.content)]

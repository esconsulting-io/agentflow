"""Round-trip integration coverage for `read_file("kb://<kb_id>/<doc_id>")`."""

from __future__ import annotations

import os
from typing import Any
import uuid

import pytest
import sqlalchemy as sa

from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.knowledge.kb_persistence import build_kb_config_dict
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.basic import file_operations
from tools.basic.file_operations import read_file

_AUTH_REFUSAL_MESSAGE = "KB document not found"


def _pg_available() -> bool:
    return bool(os.getenv("DATABASE_URL"))


pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _pg_available(),
        reason="DATABASE_URL required for KB read_file integration tests",
    ),
]


def _build_seed_kb_config(*, name: str, description: str) -> dict[str, Any]:
    """Build a complete KB config dict using the production serializer.

    ``KnowledgeBase.load_from_database`` requires a config dict with all the
    keys produced by ``build_kb_config_dict``; a stub like
    ``{"vector_db": {"type": "pgvector"}}`` makes the load raise KeyError and
    the auth gate then refuses with the same wording as a missing document.
    The tests that exercise the round-trip and the per-user readability gate
    need the KB to actually load, so seed a real config here.
    """
    kb = KnowledgeBase(name=name, description=description, tenant="syncly")
    return build_kb_config_dict(kb)


class _FakeS3Service:
    """Stand-in S3 service that serves seeded bytes from an in-memory map."""

    def __init__(self, contents: dict[str, bytes]) -> None:
        self._contents = contents
        self.downloads: list[str] = []

    async def get_file_metadata(self, s3_key: str) -> dict[str, Any]:
        if s3_key not in self._contents:
            raise FileNotFoundError(f"missing fake S3 object: {s3_key}")
        return {"size": len(self._contents[s3_key]), "content_type": "text/markdown", "last_modified": None}

    async def download_file(self, s3_key: str, return_content: bool = False) -> Any:
        self.downloads.append(s3_key)
        if not return_content:
            raise AssertionError("KB read_file must request raw bytes via return_content=True")
        if s3_key not in self._contents:
            raise FileNotFoundError(f"missing fake S3 object: {s3_key}")
        return self._contents[s3_key]


@pytest.fixture
async def seeded_kb_with_fake_s3(monkeypatch):
    """Seed a kb_documents row + agent assignment + matching fake-S3 payload; clean up after.

    The fixture binds the KB to a dedicated agent and seeds the KB as
    ``is_public=True`` so ``can_read_knowledge_base`` accepts the request
    user; tests that exercise refusal paths build their own seeds.
    """
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.migration_models import (
        Agent,
        AgentKnowledgeBases,
        KBDocumentModel,
        KnowledgeBaseModel,
    )

    set_current_tenant("syncly")
    kb_uuid = uuid.uuid4()
    document_id = f"doc-{uuid.uuid4().hex[:8]}"
    chunk_id = f"chunk-{uuid.uuid4().hex[:8]}"
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    source_file = "uploads/example.md"
    s3_key = f"knowledge_bases/{kb_uuid}/example.md"
    body_text = "# Example\nhello from kb"
    body_bytes = body_text.encode("utf-8")

    db = await get_database()
    async with db.async_session_factory() as session:
        # Insert parent rows first and flush so the FKs from kb_documents and
        # agent_knowledge_bases are satisfied before the child INSERTs run.
        session.add(
            Agent(
                id=agent_id,
                name=f"test_read_file_kb_agent_{agent_id[-8:]}",
                description="read_file kb:// integration fixture agent",
            )
        )
        session.add(
            KnowledgeBaseModel(
                id=kb_uuid,
                name=f"test_read_file_kb_{kb_uuid.hex[:8]}",
                description="read_file kb:// integration fixture",
                config=_build_seed_kb_config(
                    name=f"test_read_file_kb_{kb_uuid.hex[:8]}",
                    description="read_file kb:// integration fixture",
                ),
                is_public=True,
            )
        )
        await session.flush()

        session.add(
            KBDocumentModel(
                id=chunk_id,
                kb_id=kb_uuid,
                document_id=document_id,
                chunk_index=0,
                content="seeded content",
                chunk_metadata={"source_file": source_file},
                source_file=source_file,
                s3_key=s3_key,
            )
        )
        session.add(
            AgentKnowledgeBases(
                agent_id=agent_id,
                knowledge_base_id=kb_uuid,
                is_active=True,
            )
        )
        await session.commit()

    fake_s3 = _FakeS3Service({s3_key: body_bytes})
    monkeypatch.setattr(file_operations, "get_s3_service", lambda _tenant: fake_s3)

    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|kb-reader"),
        agent_id=agent_id,
    )

    try:
        yield {
            "kb_id": str(kb_uuid),
            "document_id": document_id,
            "source_file": source_file,
            "s3_key": s3_key,
            "body_text": body_text,
            "body_bytes": body_bytes,
            "fake_s3": fake_s3,
            "agent_id": agent_id,
        }
    finally:
        clear_context()
        set_current_tenant("syncly")
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(AgentKnowledgeBases).where(AgentKnowledgeBases.knowledge_base_id == kb_uuid)
            )
            await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == kb_uuid))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_uuid))
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()
        set_current_tenant(None)


async def test_read_file_kb_uri_round_trip(seeded_kb_with_fake_s3):
    fixture = seeded_kb_with_fake_s3
    result = await read_file(f"kb://{fixture['kb_id']}/{fixture['document_id']}")

    assert fixture["body_text"] in result
    assert fixture["source_file"] in result
    assert fixture["kb_id"] in result
    assert fixture["document_id"] in result
    assert fixture["fake_s3"].downloads == [fixture["s3_key"]]


async def test_read_file_kb_uri_missing_document_raises_tool_error(seeded_kb_with_fake_s3):
    fixture = seeded_kb_with_fake_s3
    with pytest.raises(ToolError) as exc_info:
        await read_file(f"kb://{fixture['kb_id']}/nonexistent")
    assert _AUTH_REFUSAL_MESSAGE in str(exc_info.value)


async def test_read_file_kb_uri_refuses_unassigned_kb(seeded_kb_with_fake_s3):
    """An LLM that guesses a kb_id the agent isn't assigned to must hit the
    same 'not found' wording as a missing document — no information leak."""
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.migration_models import KBDocumentModel, KnowledgeBaseModel

    fixture = seeded_kb_with_fake_s3
    set_current_tenant("syncly")
    other_kb_uuid = uuid.uuid4()
    other_document_id = f"doc-{uuid.uuid4().hex[:8]}"
    other_chunk_id = f"chunk-{uuid.uuid4().hex[:8]}"

    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(
            KnowledgeBaseModel(
                id=other_kb_uuid,
                name=f"test_unassigned_kb_{other_kb_uuid.hex[:8]}",
                description="unassigned KB for refusal test",
                config=_build_seed_kb_config(
                    name=f"test_unassigned_kb_{other_kb_uuid.hex[:8]}",
                    description="unassigned KB for refusal test",
                ),
                is_public=True,
            )
        )
        session.add(
            KBDocumentModel(
                id=other_chunk_id,
                kb_id=other_kb_uuid,
                document_id=other_document_id,
                chunk_index=0,
                content="should never be served",
                chunk_metadata={"source_file": "uploads/other.md"},
                source_file="uploads/other.md",
                s3_key=f"knowledge_bases/{other_kb_uuid}/other.md",
            )
        )
        await session.commit()

    try:
        with pytest.raises(ToolError) as exc_info:
            await read_file(f"kb://{other_kb_uuid}/{other_document_id}")
        # Identical wording to the missing-document case proves the LLM
        # can't distinguish "unauthorized" from "not present".
        assert str(exc_info.value).endswith(f": {_AUTH_REFUSAL_MESSAGE}")
        # And no S3 fetch happened — the auth gate refused before download.
        assert fixture["fake_s3"].downloads == []
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == other_kb_uuid))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == other_kb_uuid))
            await session.commit()
        set_current_tenant(None)


async def test_read_file_kb_uri_refuses_unreadable_kb(monkeypatch):
    """Agent IS assigned the KB but the user lacks the per-user read policy
    (private KB owned by a different user, requester is not tenant admin) —
    must refuse with the same wording."""
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.migration_models import (
        Agent,
        AgentKnowledgeBases,
        KBDocumentModel,
        KnowledgeBaseModel,
    )

    set_current_tenant("syncly")
    kb_uuid = uuid.uuid4()
    document_id = f"doc-{uuid.uuid4().hex[:8]}"
    chunk_id = f"chunk-{uuid.uuid4().hex[:8]}"
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    s3_key = f"knowledge_bases/{kb_uuid}/private.md"

    db = await get_database()
    async with db.async_session_factory() as session:
        # Insert parent rows first and flush so the FKs from kb_documents and
        # agent_knowledge_bases are satisfied before the child INSERTs run.
        session.add(
            Agent(
                id=agent_id,
                name=f"test_unreadable_kb_agent_{agent_id[-8:]}",
                description="agent bound to KB it can't read",
            )
        )
        session.add(
            KnowledgeBaseModel(
                id=kb_uuid,
                name=f"test_unreadable_kb_{kb_uuid.hex[:8]}",
                description="private KB owned by different user",
                config=_build_seed_kb_config(
                    name=f"test_unreadable_kb_{kb_uuid.hex[:8]}",
                    description="private KB owned by different user",
                ),
                is_public=False,
                created_by_user_id=canonical_test_user_id("auth0|other-owner"),
            )
        )
        await session.flush()

        session.add(
            KBDocumentModel(
                id=chunk_id,
                kb_id=kb_uuid,
                document_id=document_id,
                chunk_index=0,
                content="private content",
                chunk_metadata={"source_file": "uploads/private.md"},
                source_file="uploads/private.md",
                s3_key=s3_key,
            )
        )
        session.add(
            AgentKnowledgeBases(
                agent_id=agent_id,
                knowledge_base_id=kb_uuid,
                is_active=True,
            )
        )
        await session.commit()

    fake_s3 = _FakeS3Service({s3_key: b"never served"})
    monkeypatch.setattr(file_operations, "get_s3_service", lambda _tenant: fake_s3)

    set_full_context_fixture(
        bearer_token=None,
        tenant_id="syncly",
        user_id=canonical_test_user_id("auth0|kb-reader"),
        agent_id=agent_id,
    )

    try:
        with pytest.raises(ToolError) as exc_info:
            await read_file(f"kb://{kb_uuid}/{document_id}")
        assert str(exc_info.value).endswith(f": {_AUTH_REFUSAL_MESSAGE}")
        assert fake_s3.downloads == []
    finally:
        clear_context()
        set_current_tenant("syncly")
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(AgentKnowledgeBases).where(AgentKnowledgeBases.knowledge_base_id == kb_uuid)
            )
            await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == kb_uuid))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_uuid))
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()
        set_current_tenant(None)

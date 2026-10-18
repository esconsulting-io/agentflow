"""Round-trip integration coverage for `read_file("kb://<kb_id>/<doc_id>")`."""

from __future__ import annotations

from io import BytesIO
import json
import os
from pathlib import Path
import sys
from typing import Any
import uuid

import pytest
import pytest_asyncio
import sqlalchemy as sa

from framework.context.tool_context import clear_context
from framework.database.connection import _tenant_database_registry
from framework.database.tenant_provisioning import TenantProvisioner
from framework.exceptions import ToolError
from framework.knowledge.kb_persistence import build_kb_config_dict
from framework.knowledge.knowledge_base import KnowledgeBase
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.basic import file_operations
from tools.basic.file_operations import read_file

_AUTH_REFUSAL_MESSAGE = "KB document not found"
# A disposable tenant database, provisioned and migrated for this module and dropped afterwards.
_TENANT = f"processing-test-read-file-kb-{uuid.uuid4().hex[:12]}"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio,
]


@pytest_asyncio.fixture(scope="module", loop_scope="module", autouse=True)
async def _disposable_tenant():
    if not os.getenv("DATABASE_URL"):
        pytest.fail("read_file KB integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    if not await provisioner.create_database(_TENANT):
        raise RuntimeError(f"Disposable tenant database already exists: {_TENANT}")
    try:
        await provisioner.run_migrations(_TENANT)
        yield
    finally:
        # Each test runs on its own event loop, so the cached tenant engine belongs to a closed loop; drop the
        # reference and let the forced drop terminate its connections.
        _tenant_database_registry.detach_for_testing(_TENANT)
        await provisioner.deprovision_tenant(_TENANT, force=True, deprovision_s3_bucket=False)


def _build_seed_kb_config(*, name: str, description: str) -> dict[str, Any]:
    """Build a complete KB config dict using the production serializer.

    ``KnowledgeBase.load_from_database`` requires a config dict with all the
    keys produced by ``build_kb_config_dict``; a stub like
    ``{"vector_db": {"type": "pgvector"}}`` makes the load raise KeyError and
    the auth gate then refuses with the same wording as a missing document.
    The tests that exercise the round-trip and the per-user readability gate
    need the KB to actually load, so seed a real config here.
    """
    kb = KnowledgeBase(name=name, description=description, tenant=_TENANT)
    return build_kb_config_dict(kb)


class _FakeS3Service:
    """Stand-in S3 service that serves seeded bytes from an in-memory map."""

    def __init__(self, contents: dict[str, bytes]) -> None:
        self._contents = contents
        self.downloads: list[str] = []
        self.uploads: list[str] = []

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

    async def upload_kb_file(self, *, kb_id: str, local_file_path: str) -> str:
        s3_key = f"knowledge_bases/{kb_id}/{Path(local_file_path).name}"
        self._contents[s3_key] = Path(local_file_path).read_bytes()
        self.uploads.append(s3_key)
        return s3_key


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

    set_current_tenant(_TENANT)
    kb_uuid = uuid.uuid4()
    document_id = f"doc-{uuid.uuid4().hex[:8]}"
    chunk_id = f"chunk-{uuid.uuid4().hex[:8]}"
    agent_id = f"agent-{uuid.uuid4().hex[:8]}"
    source_file = "uploads/storage-prefix-example.md"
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
                chunk_metadata={"source_file": source_file, "file_name": "example.md"},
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
        tenant_id=_TENANT,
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
        set_current_tenant(_TENANT)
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
    citation = json.loads(result.split("**Citation:** ", 1)[1].splitlines()[0])
    assert citation == {
        "type": "kb_document",
        "url": f"kb://{fixture['kb_id']}/{fixture['document_id']}",
        "file": "example.md",
        "kb_name": f"test_read_file_kb_{fixture['kb_id'].replace('-', '')[:8]}",
        "start_line": "1",
        "end_line": "2",
    }


def _structured_source_bytes(source_name: str) -> tuple[bytes, str]:
    if source_name.endswith(".pdf"):
        import pymupdf

        document = pymupdf.open()
        page = document.new_page()
        sentinel = "PDF source sentinel from persisted KB bytes"
        page.insert_text((72, 72), sentinel)
        payload = document.tobytes()
        document.close()
        return payload, sentinel
    if source_name.endswith(".docx"):
        import docx

        document = docx.Document()
        sentinel = "DOCX source sentinel from persisted KB bytes"
        document.add_paragraph(sentinel)
        buffer = BytesIO()
        document.save(buffer)
        return buffer.getvalue(), sentinel
    if source_name.endswith(".xlsx"):
        import openpyxl

        workbook = openpyxl.Workbook()
        worksheet = workbook.active
        worksheet.append(["row", "value"])
        for row_number in range(1, 1206):
            worksheet.append([row_number, f"persisted-xlsx-value-{row_number}"])
        buffer = BytesIO()
        workbook.save(buffer)
        return buffer.getvalue(), "persisted-xlsx-value-1205"
    if source_name.endswith(".pptx"):
        import pptx

        presentation = pptx.Presentation()
        slide = presentation.slides.add_slide(presentation.slide_layouts[1])
        sentinel = "PPTX source sentinel from persisted KB bytes"
        slide.shapes.title.text = sentinel
        buffer = BytesIO()
        presentation.save(buffer)
        return buffer.getvalue(), sentinel
    raise AssertionError(f"Unsupported structured source fixture: {source_name}")


async def _replace_seeded_source(fixture: dict[str, Any], *, source_name: str, payload: bytes) -> str:
    from framework.database.connection import get_database
    from framework.database.migration_models import KBDocumentModel

    s3_key = f"knowledge_bases/{fixture['kb_id']}/{source_name}"
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(KBDocumentModel)
            .where(KBDocumentModel.document_id == fixture["document_id"])
            .values(
                source_file=f"uploads/{source_name}",
                s3_key=s3_key,
                chunk_metadata={"source_file": f"uploads/{source_name}"},
            )
        )
        await session.commit()
    fixture["fake_s3"]._contents.clear()
    fixture["fake_s3"]._contents[s3_key] = payload
    fixture["fake_s3"].downloads.clear()
    return s3_key


async def test_read_file_kb_uri_pages_without_skipping_content_above_character_cap(seeded_kb_with_fake_s3):
    fixture = seeded_kb_with_fake_s3
    lines = [f"SOURCE-LINE-{index:05d}-" + ("x" * 980) for index in range(1, 5_001)]
    await _replace_seeded_source(
        fixture,
        source_name="large-source.txt",
        payload="\n".join(lines).encode(),
    )

    first_page = await read_file(f"kb://{fixture['kb_id']}/{fixture['document_id']}")
    assert lines[0] in first_page
    next_start_line = int(first_page.rsplit("start_line=", 1)[1].split("]", 1)[0])
    assert lines[next_start_line - 2] in first_page
    assert lines[next_start_line - 1] not in first_page

    second_page = await read_file(
        f"kb://{fixture['kb_id']}/{fixture['document_id']}",
        start_line=next_start_line,
    )
    assert lines[next_start_line - 2] not in second_page
    assert lines[next_start_line - 1] in second_page
    assert lines[-1] in second_page
    assert "more content available" not in second_page
    first_citation = json.loads(first_page.split("**Citation:** ", 1)[1].splitlines()[0])
    second_citation = json.loads(second_page.split("**Citation:** ", 1)[1].splitlines()[0])
    assert first_citation["start_line"] == "1"
    assert int(first_citation["end_line"]) == next_start_line - 1
    assert int(second_citation["start_line"]) == next_start_line
    assert int(second_citation["end_line"]) == len(lines)


async def test_mixed_file_creation_persists_every_uploaded_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.migration_models import Agent, AgentKnowledgeBases, KBDocumentModel, KnowledgeBaseModel
    from framework.knowledge import creation_runtime, kb_registry, knowledge_base
    from framework.knowledge.base import BaseEmbedder
    from framework.services import s3_service
    from framework.utils.file_utils import determine_source_type

    class _DeterministicEmbedder(BaseEmbedder):
        async def embed_documents(self, documents: list[str]) -> list[list[float]]:
            return [[float(index), *([0.0] * 1534), 1.0] for index, _document in enumerate(documents)]

        async def embed_query(self, _query: str) -> list[float]:
            return [*([0.0] * 1535), 1.0]

        def get_embedding_dimension(self) -> int:
            return 1536

    import pymupdf

    monkeypatch.setitem(sys.modules, "fitz", pymupdf)
    source_specs = [
        ("source.pdf", *_structured_source_bytes("source.pdf")),
        ("source.docx", *_structured_source_bytes("source.docx")),
        ("source.xlsx", *_structured_source_bytes("source.xlsx")),
        ("source.pptx", *_structured_source_bytes("source.pptx")),
        ("source.txt", b"TXT source sentinel from persisted KB bytes", "TXT source sentinel"),
    ]
    source_paths: list[str] = []
    for source_name, payload, _sentinel in source_specs:
        source_path = tmp_path / source_name
        source_path.write_bytes(payload)
        source_paths.append(str(source_path))

    kb = KnowledgeBase(
        name=f"mixed-file-regression-{uuid.uuid4().hex[:8]}",
        description="mixed-file-regression",
        source_paths=source_paths,
        source_type=determine_source_type(source_paths),
        tenant=_TENANT,
        is_public=True,
    )
    kb._embedder = _DeterministicEmbedder()
    fake_s3 = _FakeS3Service({})
    monkeypatch.setattr(s3_service, "get_s3_service", lambda _tenant: fake_s3)
    monkeypatch.setattr(knowledge_base, "get_s3_service", lambda _tenant: fake_s3)

    set_current_tenant(_TENANT)
    db = await get_database()
    agent_id = f"mixed-file-agent-{uuid.uuid4().hex[:8]}"
    try:
        indexed_documents = await creation_runtime.process_and_index_kb(kb)
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=agent_id, description="mixed-file creation regression"))
            session.add(
                AgentKnowledgeBases(
                    agent_id=agent_id,
                    knowledge_base_id=uuid.UUID(kb.id),
                    is_active=True,
                )
            )
            await session.commit()
            rows = (
                await session.execute(
                    sa.select(
                        KBDocumentModel.document_id,
                        KBDocumentModel.source_file,
                        KBDocumentModel.content,
                    ).where(KBDocumentModel.kb_id == uuid.UUID(kb.id))
                )
            ).all()

        persisted_extensions = {Path(row.source_file).suffix for row in rows}
        assert len(indexed_documents) == 5
        assert len(fake_s3.uploads) == len(set(fake_s3.uploads)) == 5
        # One document per source; large sources legitimately persist multiple chunk rows.
        assert len({row.document_id for row in rows}) == 5
        assert persisted_extensions == {".pdf", ".docx", ".xlsx", ".pptx", ".txt"}

        await creation_runtime.register_kb_in_registry(kb, strict=True)
        monkeypatch.setattr(file_operations, "get_s3_service", lambda _tenant: fake_s3)
        set_full_context_fixture(
            bearer_token=None,
            tenant_id=_TENANT,
            user_id=canonical_test_user_id("auth0|mixed-file-reader"),
            agent_id=agent_id,
        )
        document_ids_by_extension: dict[str, str] = {}
        for row in rows:
            document_ids_by_extension.setdefault(Path(row.source_file).suffix, row.document_id)
        for source_name, _payload, sentinel in source_specs:
            extension = Path(source_name).suffix
            loaded_source = await read_file(f"kb://{kb.id}/{document_ids_by_extension[extension]}")
            assert sentinel in loaded_source
    finally:
        clear_context()
        kb_registry.unregister_if_current(kb)
        await kb.close()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(AgentKnowledgeBases).where(AgentKnowledgeBases.knowledge_base_id == uuid.UUID(kb.id))
            )
            await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == uuid.UUID(kb.id)))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == uuid.UUID(kb.id)))
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()
        set_current_tenant(None)


async def test_read_file_kb_uri_missing_document_raises_tool_error(seeded_kb_with_fake_s3):
    fixture = seeded_kb_with_fake_s3
    with pytest.raises(ToolError) as exc_info:
        await read_file(f"kb://{fixture['kb_id']}/nonexistent")
    assert _AUTH_REFUSAL_MESSAGE in str(exc_info.value)
    assert exc_info.value.error_type == "NOT_FOUND"


async def test_read_file_kb_uri_refuses_unassigned_kb(seeded_kb_with_fake_s3):
    """An LLM that guesses a kb_id the agent isn't assigned to must hit the
    same 'not found' wording as a missing document — no information leak."""
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.migration_models import KBDocumentModel, KnowledgeBaseModel

    fixture = seeded_kb_with_fake_s3
    set_current_tenant(_TENANT)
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
        # Identical lead wording to the missing-document case proves the LLM
        # can't distinguish "unauthorized" from "not present".
        assert _AUTH_REFUSAL_MESSAGE in str(exc_info.value)
        assert exc_info.value.error_type == "NOT_FOUND"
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

    set_current_tenant(_TENANT)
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
        tenant_id=_TENANT,
        user_id=canonical_test_user_id("auth0|kb-reader"),
        agent_id=agent_id,
    )

    try:
        with pytest.raises(ToolError) as exc_info:
            await read_file(f"kb://{kb_uuid}/{document_id}")
        assert _AUTH_REFUSAL_MESSAGE in str(exc_info.value)
        assert exc_info.value.error_type == "NOT_FOUND"
        assert fake_s3.downloads == []
    finally:
        clear_context()
        set_current_tenant(_TENANT)
        async with db.async_session_factory() as session:
            await session.execute(
                sa.delete(AgentKnowledgeBases).where(AgentKnowledgeBases.knowledge_base_id == kb_uuid)
            )
            await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == kb_uuid))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_uuid))
            await session.execute(sa.delete(Agent).where(Agent.id == agent_id))
            await session.commit()
        set_current_tenant(None)

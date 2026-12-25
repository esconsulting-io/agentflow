"""Reindex uses retained generations and publishes the entire KB atomically.

These cases detect resurrection from leftover storage objects, partial publication,
and a worker publishing after removal or cancellation. Storage and embeddings are
doubled; admission, job ownership, source custody and publication use PostgreSQL.
"""

import hashlib
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest
import sqlalchemy as sa

from agentflow_core.batch import refresh
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    BatchJobAlreadyExists,
    defer_processing_job,
    get_status,
    mark_failed,
    mark_processing,
)
from agentflow_core.batch.processor import process_kb_index_job
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.database.connection import get_async_session, get_database
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost
from agentflow_core.domain_errors import SourceGenerationConflict
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.chunking import BaseChunker
from agentflow_core.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from agentflow_core.knowledge.knowledge_base import clear_shared_embedders_for_testing
from agentflow_core.knowledge.source_files import SourceVersion, read_source_file_page
from tests.fixtures.knowledge_base_rows import write_kb_row
from tests.fixtures.principals import canonical_test_user_id
from tests.integration.test_kb_source_ingestion import _failed_sources, _publish, _register, _source

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]


async def _chunks(kb_id):
    async with get_async_session() as session:
        return (
            await session.execute(
                sa.text("SELECT document_id, content FROM kb_documents WHERE kb_id=:id ORDER BY document_id"),
                {"id": UUID(kb_id)},
            )
        ).all()


async def test_explicit_powerpoint_rebuild_adds_notes_and_image_text_from_retained_original(
    source_kb, processing_tenant, funded_processing_tenant, monkeypatch, tmp_path
):
    """A pre-upgrade index must be replaced atomically with current retained-source evidence."""
    from io import BytesIO

    from botocore.exceptions import ClientError
    from PIL import Image, ImageDraw
    from pptx import Presentation
    from pptx.util import Inches

    from agentflow_core.document_parsing import slide_archive
    from agentflow_core.knowledge import source_text
    from agentflow_core.knowledge.source_text import SourceTextReference
    from agentflow_core.knowledge.sources import slide_deck
    from agentflow_core.knowledge.sources.pptx import read_powerpoint
    from agentflow_core.llm.litellm_service import LiteLLMService
    from tests.fixtures.pdf_documents import Page, Text, build_pdf

    kb, database = source_kb
    budget_context, _fence, _authority = funded_processing_tenant
    notes = "Presenter-only exception: contact the private recovery coordinator."
    visible = "Urgent supplier incidents require escalation within four hours."
    image_text = "Control 7391: Quarterly recovery review"
    obsolete = "Retired extraction marker must disappear after the explicit rebuild."
    screenshot = Image.new("RGB", (900, 150), "white")
    ImageDraw.Draw(screenshot).text((20, 30), image_text, fill="black", font_size=30)
    image_bytes = BytesIO()
    screenshot.save(image_bytes, "PNG")
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(6), Inches(1)).text = visible
    table = slide.shapes.add_table(2, 2, 0, Inches(1), Inches(6), Inches(2)).table
    for row_index, row in enumerate([["Service", "Target"], ["Production recovery", "4 hours"]]):
        for column_index, value in enumerate(row):
            table.cell(row_index, column_index).text = value
    slide.shapes.add_picture(BytesIO(image_bytes.getvalue()), 0, Inches(3), width=Inches(6))
    slide.notes_slide.notes_text_frame.text = notes
    original = tmp_path / "original.pptx"
    presentation.save(original)
    payload = original.read_bytes()
    source = _source(kb.id, "recovery-deck", payload).model_copy(
        update={
            "object_key": f"knowledge_bases/{kb.id}/recovery-deck.pptx",
            "source_file": "original/recovery-deck.pptx",
            "original_filename": "recovery-deck.pptx",
            "media_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        }
    )
    version = (await _register(kb.id, [source]))[0]
    await database.add_document_chunks(
        document_id=source.document_id,
        source_file=source.source_file,
        s3_key=source.object_key,
        file_hash=source.checksum_sha256,
        source_version=version,
        chunks=[Document(id="legacy-visible-only", content=f"{visible}\n{obsolete}", metadata={})],
        embeddings=[[0.1] * 1536],
    )
    incumbent = "\n".join(content for _identity, content in await _chunks(kb.id))
    assert notes not in incumbent
    assert image_text not in incumbent
    assert obsolete in incumbent
    downloads = []
    embedded = []
    extraction_keys = []

    # This test owns upgrade/publication, not the external OCR engine. Seed a
    # real archive for the exact retained bytes using the production archive
    # builder and native reader, with only the OCR process boundary controlled.
    rendered = tmp_path / "rendered.pdf"
    rendered.write_bytes(build_pdf([Page([Text((30, 40), image_text, size=20)], (720, 540))]))
    find_executable = slide_deck.shutil.which
    monkeypatch.setattr(
        slide_deck.shutil,
        "which",
        lambda name: "/test/tesseract" if name == "tesseract" else find_executable(name),
    )
    monkeypatch.setattr(
        slide_archive.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(stdout=f"{image_text}\n".encode())
    )
    native, _metadata = await read_powerpoint(str(original))
    checksum = hashlib.sha256(payload).hexdigest()
    cached_key = slide_deck.asset_key(source.object_key, checksum)
    objects = {
        source.object_key: payload,
        cached_key: slide_archive._render_archive(rendered, [native], source.object_key, checksum),
    }

    class Store:
        async def list_kb_files(self, _kb_id):
            raise AssertionError("Explicit rebuild must use retained source inventory")

        async def download_kb_file(self, key):
            assert key == source.object_key
            path = tmp_path / "download.pptx"
            path.write_bytes(objects[key])
            downloads.append(path)
            return str(path)

        async def download_bytes(self, key, *, max_bytes):
            if key not in objects:
                raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
            assert len(objects[key]) <= max_bytes
            return objects[key]

        async def upload_bytes(
            self, content, file_type, *parts, metadata=None, content_type=None, expected_kb_created_at=None
        ):
            key = "/".join((file_type, *parts))
            objects[key] = content
            extraction_keys.append(key)
            return key

    store = Store()

    async def embed(_self, texts, batch_size=256):
        # The incumbent remains the published generation until all new evidence
        # has been processed; the worker must never publish partial slide data.
        assert "\n".join(content for _identity, content in await _chunks(kb.id)) == incumbent
        embedded.extend(texts)
        return [[0.1] * 1536 for _ in texts]

    async def forbid_model_call(*_args, **_kwargs):
        raise AssertionError("PowerPoint rebuild must not call an image or enrichment model")

    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: store)
    monkeypatch.setattr("agentflow_core.batch.refresh.get_s3_service", lambda _tenant: store)
    monkeypatch.setattr(slide_deck, "get_s3_service", lambda _tenant: store)
    monkeypatch.setattr(source_text, "get_s3_service", lambda _tenant: store)
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    monkeypatch.setattr(LiteLLMService, "create_chat_completion", forbid_model_call)
    submission = await refresh.submit_reindex_job(
        kb=kb,
        user_id=canonical_test_user_id("native-reader-rebuild-owner"),
        tenant_id=processing_tenant,
        budget_context=budget_context,
    )
    try:
        await process_kb_index_job(
            job_id=submission.job_id,
            request_payload={"kb_id": kb.id},
            tenant_id=processing_tenant,
            operation="kb_reindex",
        )
        assert (await get_status(submission.job_id))["status"] == "completed"
        content = "\n".join(content for _identity, content in await _chunks(kb.id))
        for required in (visible, "Service | Target", "Production recovery | 4 hours", notes, image_text):
            assert required in content
            assert required in "\n".join(embedded)
        assert obsolete not in content
        assert obsolete not in "\n".join(embedded)
        current = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
        assert current.state == "indexed"
        assert current.generation != version.generation
        assert current.published_generation == current.generation
        assert current.checksum_sha256 == source.checksum_sha256
        async with get_async_session() as session:
            receipts = (
                (
                    await session.execute(
                        sa.text("SELECT DISTINCT chunk_metadata->'kb_source_text' FROM kb_documents WHERE kb_id=:id"),
                        {"id": UUID(kb.id)},
                    )
                )
                .scalars()
                .all()
            )
        assert len(receipts) == 1
        receipt = SourceTextReference.model_validate(receipts[0])
        assert receipt.original_sha256 == checksum
        assert receipt.object_key in extraction_keys
        saved_text = objects[receipt.object_key].decode("utf-8")
        assert notes in saved_text and image_text in saved_text
        assert hashlib.sha256(objects[receipt.object_key]).hexdigest() == receipt.checksum_sha256
        assert len(downloads) == 1 and not downloads[0].exists()
        assert original.read_bytes() == payload
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": submission.job_id})
            await session.commit()


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "provider_failure",
        "removed_during_build",
        "cancelled",
        "all_empty",
        "unreadable",
        "admin_edit",
        "settings_changed",
        "cold_worker_model",
    ],
)
async def test_managed_reindex_preserves_or_atomically_rebuilds_exact_originals(
    source_kb, processing_tenant, funded_processing_tenant, monkeypatch, tmp_path, outcome
):
    kb, database = source_kb
    budget_context, _fence, _authority = funded_processing_tenant
    if outcome == "cold_worker_model":
        # The KB stores a model other than the platform default; a fresh worker process with no prepared embedder
        # pins and checks the same fingerprint, because the fingerprint names the stored model.
        kb.embedding_model = "openai/text-embedding-3-large"
        kb._embedder = None
        await write_kb_row(kb)
        clear_shared_embedders_for_testing()
    contents = {
        "one": b"Supplier Alpha requires quarterly incident exercises.",
        "two": b"Supplier Beta requires annual evidence review.",
        "retired": b"Superseded supplier policy must never return.",
    }
    if outcome == "all_empty":
        contents["one"] = contents["two"] = b""
    if outcome == "unreadable":
        contents["two"] = b"This PDF is corrupt."
    sources = [_source(kb.id, identity, content) for identity, content in contents.items()]
    if outcome == "unreadable":
        sources[1] = sources[1].model_copy(
            update={
                "object_key": f"knowledge_bases/{kb.id}/two.pdf",
                "source_file": "original/two.pdf",
                "original_filename": "two.pdf",
                "media_type": "application/pdf",
            }
        )
    versions = await _register(kb.id, sources)
    for source, version in zip(sources, versions, strict=True):
        await _publish(database, source, version)
    await database.retire_source(version=versions[-1])
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    incumbent = await _chunks(kb.id)
    downloads = []
    embeddings = []
    chunked_sources = []
    if outcome == "unreadable":
        chunk_with_metadata = BaseChunker.chunk_text_with_metadata

        async def record_chunking(self, text, metadata=None, document_metadata=None):
            chunked_sources.append((metadata or {}).get("source_file"))
            return await chunk_with_metadata(self, text, metadata, document_metadata)

        monkeypatch.setattr(BaseChunker, "chunk_text_with_metadata", record_chunking)

    class Store:
        async def list_kb_files(self, _kb_id):
            raise AssertionError("Reindex must never infer its source inventory from bucket contents")

        async def download_kb_file(self, key):
            source = next(source for source in sources if source.object_key == key)
            downloads.append(key)
            path = tmp_path / f"{source.document_id}{Path(source.original_filename).suffix}"
            path.write_bytes(contents[source.document_id])
            return str(path)

    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: Store())
    monkeypatch.setattr("agentflow_core.batch.refresh.get_s3_service", lambda _tenant: Store())
    job_id = None

    async def embed(_self, texts, batch_size=256):
        embeddings.extend(texts)
        assert await _chunks(kb.id) == incumbent
        if outcome == "provider_failure":
            raise RuntimeError("Provider unavailable")
        if outcome == "removed_during_build":
            current = (await read_source_file_page(kb_id=UUID(kb.id))).sources[0]
            await database.retire_source(
                version=SourceVersion(document_id=current.document_id, generation=current.generation)
            )
        if outcome == "cancelled":
            await mark_cancelled(job_id)
        if outcome in {"admin_edit", "settings_changed"}:
            async with get_async_session() as session:
                await session.execute(
                    sa.text(
                        "UPDATE knowledge_bases SET description='Edited during rebuild', "
                        "config=CASE WHEN :change THEN jsonb_set(config, '{cache_fingerprint}', :fingerprint) "
                        "ELSE config END, updated_at=NOW() WHERE id=:id"
                    ),
                    {"id": UUID(kb.id), "change": outcome == "settings_changed", "fingerprint": '"' + "f" * 64 + '"'},
                )
                await session.commit()
        return [[0.1] * 1536 for _ in texts]

    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    submission = await refresh.submit_reindex_job(
        kb=kb,
        user_id=canonical_test_user_id("source-reindex-owner"),
        tenant_id=processing_tenant,
        budget_context=budget_context,
    )
    job_id = submission.job_id
    try:
        admitted = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert [row.document_id for row in admitted] == [row.document_id for row in before]
        assert all(
            new.state == "queued"
            and new.generation != old.generation
            and new.published_generation == old.published_generation
            for new, old in zip(admitted, before, strict=True)
        )
        assert await _chunks(kb.id) == incumbent
        await process_kb_index_job(
            job_id=job_id, request_payload={"kb_id": kb.id}, tenant_id=processing_tenant, operation="kb_reindex"
        )
        job = await get_status(job_id)
        rows = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert downloads == [sources[0].object_key, sources[1].object_key]
        assert not any("Superseded" in text for text in embeddings)
        assert not list(tmp_path.iterdir())
        if outcome in {"success", "admin_edit", "all_empty", "cold_worker_model"}:
            assert job["status"] == "completed"
            expected_chunks = (
                [] if outcome == "all_empty" else [(key, contents[key].decode()) for key in ("one", "two")]
            )
            assert await _chunks(kb.id) == expected_chunks
            if outcome == "all_empty":
                assert all(row.state == "empty" and row.published_generation is None for row in rows)
            else:
                assert all(row.state == "indexed" and row.published_generation == row.generation for row in rows)
            assert [row.checksum_sha256 for row in rows] == [
                hashlib.sha256(contents[key]).hexdigest() for key in ("one", "two")
            ]
            reloaded = await kb.load_from_database(kb.id, include_empty=True)
            assert reloaded.source_paths == [source.source_file for source in sources[:2]]
            assert reloaded.source_config.get("needs_reindex") is None
            assert reloaded._chunkless_source_paths == (set(reloaded.source_paths) if outcome == "all_empty" else set())
            if outcome == "admin_edit":
                assert reloaded.description == "Edited during rebuild"
        elif outcome == "removed_during_build":
            assert job["status"] == "failed"
            assert await _chunks(kb.id) == incumbent[1:]
        elif outcome == "cancelled":
            assert job["status"] == "cancelled"
            assert await _chunks(kb.id) == incumbent
            assert all(row.state == "failed" and row.published_generation is not None for row in rows)
        else:
            assert job["status"] == "failed"
            assert await _chunks(kb.id) == incumbent
            assert all(row.state == "failed" and row.published_generation is not None for row in rows)
            if outcome == "unreadable":
                assert embeddings == []
                assert chunked_sources == []
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": job_id})
            await session.commit()


async def test_cancelled_reindex_cannot_stamp_changed_settings_on_published_chunks(source_kb, processing_tenant):
    """A cancelled worker cannot repair old chunk fingerprints using settings saved after cancellation."""
    kb, database = source_kb
    kb.embedding_model = "openai/text-embedding-3-small"
    await write_kb_row(kb)
    source = _source(kb.id, "original")
    version = (await _register(kb.id, [source]))[0]
    await _publish(database, source, version)
    submission = await refresh.submit_reindex_job(
        kb=kb,
        user_id=canonical_test_user_id("source-reindex-owner"),
        tenant_id=processing_tenant,
        budget_context=tenant_budget_context(processing_tenant),
    )
    try:
        ownership = await mark_processing(submission.job_id)
        assert ownership is not None
        assert await mark_cancelled(submission.job_id)
        kb.chunk_size = 256
        kb.source_config["needs_reindex"] = True
        await write_kb_row(kb)
        async with get_async_session() as session:
            await session.execute(
                sa.text(
                    "UPDATE kb_documents SET chunk_metadata = chunk_metadata - 'kb_cache_fingerprint' WHERE kb_id=:id"
                ),
                {"id": UUID(kb.id)},
            )
            await session.commit()
        fingerprints = await database.cache_fingerprints()
        assert fingerprints == {None}
        chunks = await _chunks(kb.id)
        sources = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        with pytest.raises(BatchJobClaimLost):
            await refresh.process_kb_reindex_job(
                ownership=ownership, request_payload={"kb_id": kb.id}, tenant_id=processing_tenant
            )
        assert await database.cache_fingerprints() == fingerprints
        assert await _chunks(kb.id) == chunks
        assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == sources
        assert (await get_status(submission.job_id))["status"] == "cancelled"
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": submission.job_id})
            await session.commit()


@pytest.mark.parametrize("source_count", [1, 128])
async def test_reindex_admission_deduplication_and_resubmission_use_bounded_io(
    source_kb, processing_tenant, source_count
):
    """All versions and one funded job commit together; terminal jobs cannot block the next rebuild."""
    kb, _database = source_kb
    await _failed_sources(kb, [_source(kb.id, f"source-{index:04}") for index in range(source_count)])
    db = await get_database()
    statements = []
    job_ids = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    async def submit():
        return await refresh.submit_reindex_job(
            kb=kb,
            user_id=canonical_test_user_id("reindex-owner"),
            tenant_id=processing_tenant,
            budget_context=tenant_budget_context(processing_tenant),
        )

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        first = await submit()
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    job_ids.append(first.job_id)
    try:
        assert len(statements) <= 12  # Constant admission budget at both cardinalities.
        job = await get_status(first.job_id)
        versions = job["metadata"]["config"]["source_versions"]
        assert len(versions) == source_count
        assert job["metadata"]["budget_context"] == tenant_budget_context(processing_tenant).model_dump(
            mode="json", by_alias=True
        )
        admitted = (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources
        assert [(row.document_id, str(row.generation)) for row in admitted] == [
            (version["document_id"], version["generation"]) for version in versions
        ]
        duplicate = await submit()
        assert duplicate.job_id == first.job_id
        assert (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources == admitted
        ownership = await mark_processing(first.job_id)
        await mark_failed(ownership, "Provider work never started")
        assert all(
            row.state == "failed" for row in (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources
        )
        second = await submit()
        job_ids.append(second.job_id)
        assert second.job_id != first.job_id
        assert second.status == "queued"
        await mark_cancelled(second.job_id)
        assert all(
            row.state == "failed" for row in (await read_source_file_page(kb_id=UUID(kb.id), limit=1000)).sources
        )
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=ANY(:ids)"), {"ids": job_ids})
            await session.commit()


@pytest.mark.parametrize(
    "conflict", ["pending", "denied_id", "denied_name", "denied_path", "unreconciled", "collision"]
)
async def test_reindex_rejection_preserves_entire_source_inventory(source_kb, processing_tenant, monkeypatch, conflict):
    kb, _database = source_kb
    sources = [_source(kb.id, "one"), _source(kb.id, "two")]
    if conflict == "pending":
        await _register(kb.id, sources)
    elif conflict != "unreconciled":
        await _failed_sources(kb, sources)
    before = (await read_source_file_page(kb_id=UUID(kb.id))).sources
    if conflict == "collision":

        async def collide(*_args, **_kwargs):
            return "existing-job"

        monkeypatch.setattr(refresh, "create_job_in_session", collide)
    exception = BatchJobAlreadyExists if conflict == "collision" else SourceGenerationConflict
    with pytest.raises(exception):
        await refresh.submit_reindex_job(
            kb=kb,
            user_id=canonical_test_user_id("reindex-owner"),
            tenant_id=processing_tenant,
            budget_context=tenant_budget_context(processing_tenant),
            denied_document_ids=("two",) if conflict == "denied_id" else (),
            denied_file_names=(sources[1].original_filename,)
            if conflict == "denied_name"
            else (sources[1].source_file,)
            if conflict == "denied_path"
            else (),
        )
    assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == before
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT COUNT(*) FROM batch_jobs WHERE metadata->'config'->>'kb_id'=:id"), {"id": kb.id}
            )
            == 0
        )


async def test_reindex_replay_after_publication_does_not_repeat_downloads_or_provider_work(
    source_kb, processing_tenant, funded_processing_tenant, monkeypatch, tmp_path
):
    """A lost worker checkpoint must recover the committed generation without a second provider charge."""
    kb, database = source_kb
    context, _fence, _authority = funded_processing_tenant
    source = _source(kb.id, "one")
    version = (await _register(kb.id, [source]))[0]
    await _publish(database, source, version)
    downloads = []
    embeddings = []

    class Store:
        async def download_kb_file(self, key):
            downloads.append(key)
            path = tmp_path / "one.txt"
            path.write_bytes(b"Supplier incident evidence")
            return str(path)

    async def embed(_self, texts, batch_size=256):
        embeddings.extend(texts)
        return [[0.1] * 1536 for _ in texts]

    monkeypatch.setattr("agentflow_core.storage.s3_service.get_s3_service", lambda _tenant: Store())
    monkeypatch.setattr("agentflow_core.batch.refresh.get_s3_service", lambda _tenant: Store())
    monkeypatch.setattr(LiteLLMEmbedder, "embed_documents", embed)
    save_results = refresh.save_results
    interrupted_claims = []

    async def lose_checkpoint(ownership, _results):
        # The rebuild published its generation; the job's result checkpoint is lost before the job completes.
        interrupted_claims.append(ownership)
        raise BatchJobClaimLost("Checkpoint response was lost")

    monkeypatch.setattr(refresh, "save_results", lose_checkpoint)
    submission = await refresh.submit_reindex_job(
        kb=kb, user_id=canonical_test_user_id("reindex-owner"), tenant_id=processing_tenant, budget_context=context
    )
    try:
        await process_kb_index_job(
            job_id=submission.job_id,
            request_payload={"kb_id": kb.id},
            tenant_id=processing_tenant,
            operation="kb_reindex",
        )
        assert (await get_status(submission.job_id))["status"] == "processing"
        published = (await read_source_file_page(kb_id=UUID(kb.id))).sources
        assert published[0].published_generation == published[0].generation
        assert await defer_processing_job(interrupted_claims[0], "Worker checkpoint was interrupted", delay_seconds=1)
        async with get_async_session() as session:
            await session.execute(
                sa.text("UPDATE batch_jobs SET run_after=NOW() - INTERVAL '1 second' WHERE id=:id"),
                {"id": submission.job_id},
            )
            await session.commit()
        monkeypatch.setattr(refresh, "save_results", save_results)
        await process_kb_index_job(
            job_id=submission.job_id,
            request_payload={"kb_id": kb.id},
            tenant_id=processing_tenant,
            operation="kb_reindex",
        )
        job = await get_status(submission.job_id)
        assert job["status"] == "completed"
        assert downloads == [source.object_key]
        assert embeddings == ["Supplier incident evidence"]
        assert (await read_source_file_page(kb_id=UUID(kb.id))).sources == published
    finally:
        async with get_async_session() as session:
            await session.execute(sa.text("DELETE FROM batch_jobs WHERE id=:id"), {"id": submission.job_id})
            await session.commit()

"""Failed ingestion retains successful vision work without publishing partial source evidence."""

import asyncio
import hashlib
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from botocore.exceptions import ClientError
from PIL import Image, ImageDraw
import pytest

from agentflow_core.document_parsing.image_text_policy import (
    ImageTextExtractionError,
    PdfDetailRegionImageTextConfig,
    PdfRegionImageTextConfig,
    PdfTableRegionImageTextConfig,
)
from agentflow_core.knowledge.chunking import ChunkingOverrides
from agentflow_core.knowledge.source_files import SourceFileInput
from agentflow_core.knowledge.sources import image_text_cache as cache_module
from agentflow_core.knowledge.sources.file import FileKnowledgeSource
from agentflow_core.knowledge.sources.image_text_cache import ImageTextCache
from agentflow_core.storage.s3_service import S3Service
from agentflow_core.utils.service_registry import ServiceRegistry
from tests.fixtures.pdf_documents import Page, Picture, build_pdf

pytestmark = [pytest.mark.asyncio]


class StorageClient:
    """The storage boundary implements S3's atomic create and closed, bounded streams."""

    def __init__(self):
        self.objects = {}
        self.reads = []
        self.writes = []
        self.listings = []
        self.bodies = []

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, **_kwargs):
        assert IfNoneMatch == "*"
        if (Bucket, Key) in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Bucket, Key] = Body
        self.writes.append((Bucket, Key))

    def get_object(self, *, Bucket, Key):
        self.reads.append((Bucket, Key))
        content = self.objects[Bucket, Key]
        body = BytesIO(content)
        self.bodies.append(body)
        return {"Body": body, "ContentLength": len(content)}

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket, Prefix, PaginationConfig):
        self.listings.append((Bucket, Prefix))
        matches = [
            {"Key": key, "Size": len(value), "LastModified": SimpleNamespace(isoformat=lambda: "now"), "ETag": "hash"}
            for (bucket, key), value in self.objects.items()
            if bucket == Bucket and key.startswith(Prefix)
        ]
        yield {"Contents": matches[: PaginationConfig["MaxItems"]]}


@pytest.fixture
def storage(monkeypatch):
    client = StorageClient()
    # These cache contracts own S3 conditional writes; PostgreSQL fencing has real integration coverage.
    monkeypatch.setattr("agentflow_core.storage.s3_service.begin_kb_storage_write", AsyncMock(return_value=None))

    def service(tenant):
        store = S3Service(tenant)
        store.s3_client = client
        return store

    monkeypatch.setattr(cache_module, "get_s3_service", service)
    return client


def completion(text):
    return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=text))])


def source_record(path: Path):
    return SourceFileInput(
        document_id="supplier-policy",
        object_key="knowledge_bases/11111111-1111-4111-8111-111111111111/supplier.pdf",
        source_file="supplier.pdf",
        original_filename="supplier.pdf",
        size_bytes=path.stat().st_size,
        checksum_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


@pytest.mark.parametrize(
    ("policy", "first_reply"),
    [
        (PdfRegionImageTextConfig(model="openai/gpt-5.4-mini"), "    Requirement [unreadable] 0"),
        (PdfDetailRegionImageTextConfig(model="anthropic/claude-sonnet-4-6"), "Requirement 0"),
    ],
)
async def test_retry_reuses_only_completed_images_and_keeps_their_original_usage_receipts(
    tmp_path, monkeypatch, storage, policy, first_reply
):
    path = tmp_path / "supplier.pdf"
    pages = []
    for index in range(3):
        image = Image.new("RGB", (450, 200), "white")
        ImageDraw.Draw(image).text((20, 30), f"Supplier requirement {index}", font_size=24, fill="black")
        buffer = BytesIO()
        image.save(buffer, "PNG")
        pages.append(Page([Picture((36, 80, 560, 440), buffer.getvalue())]))
    path.write_bytes(build_pdf(pages))
    model = SimpleNamespace(
        create_chat_completion=AsyncMock(side_effect=[completion(first_reply), RuntimeError("provider unavailable")])
    )
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: model)
    record = source_record(path)

    def source():
        return FileKnowledgeSource(
            paths=[str(path)],
            file_sources={str(path): record},
            image_text_kb_id="11111111-1111-4111-8111-111111111111",
            tenant_id="contoso",
            image_text=policy,
            chunking_overrides=ChunkingOverrides(chunk_size=4000, overlap=0.15),
        )

    failed = source()
    assert [document async for document in failed.load()] == []
    assert failed.extraction_errors == {"supplier.pdf": "Image text processing failed; retry processing"}
    assert len(storage.objects) == 1
    retained = json.loads(next(iter(storage.objects.values())))
    original_usage = model.create_chat_completion.await_args_list[0].kwargs["usage_event_key"]
    assert retained["text"] == first_reply and retained["usage_event_key"] == original_usage

    model.create_chat_completion.side_effect = [completion("Requirement 1"), completion("Requirement 2")]
    retried = source()
    documents = [document async for document in retried.load()]
    assert [document.metadata["page_number"] for document in documents] == [1, 2, 3]
    assert first_reply in documents[0].content
    assert all(f"Requirement {index}" in documents[index].content for index in (1, 2))
    [receipt] = documents[0].metadata["image_text"]["regions"]
    assert receipt["usage_event_key"] == original_usage
    assert ("partly_unreadable" in receipt) == ("[unreadable]" in first_reply)
    if "[unreadable]" in first_reply:
        assert receipt["partly_unreadable"] is True
    assert retried.extraction_errors == {}
    assert model.create_chat_completion.await_count == 4  # Two attempts, one successful result reused.
    assert len(storage.objects) == 3 and len(storage.reads) == 1 and len(storage.listings) == 2
    assert all(body.closed for body in storage.bodies)


@pytest.mark.parametrize(
    "changed",
    [
        "tenant",
        "kb",
        "document",
        "original_key",
        "original_bytes",
        "model",
        "prompt",
        "budget",
        "version",
        "table_version",
        "detail_version",
    ],
)
async def test_reuse_never_crosses_original_or_processing_identity(tmp_path, monkeypatch, storage, changed):
    buffer = BytesIO()
    Image.new("RGB", (80, 20), "white").save(buffer, "PNG")
    pixels = buffer.getvalue()
    path = tmp_path / "supplier.pdf"
    path.write_bytes(b"original source")
    record = source_record(path)
    config = PdfRegionImageTextConfig(model="openai/gpt-5.4-mini")
    model = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion("Supplier requirement")))
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: model)
    cache = ImageTextCache(
        tenant_id="contoso", kb_id="11111111-1111-4111-8111-111111111111", source=record, config=config
    )
    await cache.load({hashlib.sha256(pixels).hexdigest()})
    await cache.transcribe(pixels)
    tenant, kb = "contoso", "11111111-1111-4111-8111-111111111111"
    if changed == "tenant":
        tenant = "other"
    elif changed == "kb":
        kb = "22222222-2222-4222-8222-222222222222"
        record = record.model_copy(
            update={"object_key": "knowledge_bases/22222222-2222-4222-8222-222222222222/supplier.pdf"}
        )
    elif changed == "document":
        record = record.model_copy(update={"document_id": "other-source"})
    elif changed == "original_key":
        record = record.model_copy(
            update={"object_key": "knowledge_bases/11111111-1111-4111-8111-111111111111/replaced.pdf"}
        )
    elif changed == "original_bytes":
        record = record.model_copy(update={"checksum_sha256": hashlib.sha256(b"changed source").hexdigest()})
    elif changed == "model":
        config = PdfRegionImageTextConfig(model="openai/gpt-5.4")
    elif changed == "prompt":
        monkeypatch.setattr(cache_module, "image_text_prompt", lambda _config: "Changed prompt")
    elif changed == "budget":
        config = PdfRegionImageTextConfig(model="openai/gpt-5.4-mini", max_regions=32)
    elif changed == "version":
        config = PdfRegionImageTextConfig(version="pdf-region-v3", model="openai/gpt-5.4-mini")
    elif changed == "table_version":
        config = PdfTableRegionImageTextConfig(model="openai/gpt-5.4-mini")
    elif changed == "detail_version":
        config = PdfDetailRegionImageTextConfig(model="openai/gpt-5.4-mini")
    changed_cache = ImageTextCache(tenant_id=tenant, kb_id=kb, source=record, config=config)
    await changed_cache.load({hashlib.sha256(pixels).hexdigest()})
    await changed_cache.transcribe(pixels)
    assert model.create_chat_completion.await_count == 2
    assert len(storage.objects) == 2 and storage.reads == []


@pytest.mark.parametrize("reply", ["Supplier requirement", "Supplier [unreadable] requirement"])
@pytest.mark.parametrize("corruption", ["text", "binding", "image", "receipt_shape"])
async def test_corrupt_receipt_fails_without_spending_on_a_silent_replacement(
    tmp_path, monkeypatch, storage, corruption, reply
):
    path = tmp_path / "supplier.pdf"
    path.write_bytes(b"original source")
    model = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion(reply)))
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: model)
    kwargs = {
        "tenant_id": "contoso",
        "kb_id": "11111111-1111-4111-8111-111111111111",
        "source": source_record(path),
        "config": PdfRegionImageTextConfig(model="openai/gpt-5.4-mini"),
    }
    first = ImageTextCache(**kwargs)
    await first.transcribe(b"pixels")
    key = next(iter(storage.objects))
    receipt = json.loads(storage.objects[key])
    if corruption == "text":
        receipt["text"] = f"Fabricated {reply}"
    elif corruption == "binding":
        receipt["binding"]["tenant_id"] = "other"
    elif corruption == "image":
        receipt["image_sha256"] = "0" * 64
    else:
        receipt["unexpected"] = "field"
    storage.objects[key] = json.dumps(receipt).encode()
    retry = ImageTextCache(**kwargs)
    with pytest.raises(ImageTextExtractionError, match="Saved image transcription"):
        await retry.load({hashlib.sha256(b"pixels").hexdigest()})
    assert model.create_chat_completion.await_count == 1 and len(storage.writes) == 1


async def test_concurrent_create_keeps_the_winner_and_its_usage_receipt(tmp_path, monkeypatch, storage):
    path = tmp_path / "supplier.pdf"
    path.write_bytes(b"original source")
    model = SimpleNamespace(
        create_chat_completion=AsyncMock(
            side_effect=[completion("First transcription"), completion("Second transcription")]
        )
    )
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: model)
    kwargs = {
        "tenant_id": "contoso",
        "kb_id": "11111111-1111-4111-8111-111111111111",
        "source": source_record(path),
        "config": PdfRegionImageTextConfig(model="openai/gpt-5.4-mini"),
    }
    winner = await ImageTextCache(**kwargs).transcribe(b"pixels")
    loser = await ImageTextCache(**kwargs).transcribe(b"pixels")
    assert loser == winner and loser.text == "First transcription"
    assert len(storage.objects) == 1 and len(storage.writes) == 1 and len(storage.reads) == 1
    assert winner.usage_event_key != model.create_chat_completion.await_args_list[1].kwargs["usage_event_key"]


@pytest.mark.parametrize("count", [1, 17])
async def test_warm_retry_lists_once_and_bounds_reads_without_new_model_calls(tmp_path, monkeypatch, storage, count):
    path = tmp_path / "supplier.pdf"
    path.write_bytes(b"original source")
    model = SimpleNamespace(create_chat_completion=AsyncMock(return_value=completion("Supplier requirement")))
    monkeypatch.setattr(ServiceRegistry, "get", lambda *_args: model)
    kwargs = {
        "tenant_id": "contoso",
        "kb_id": "11111111-1111-4111-8111-111111111111",
        "source": source_record(path),
        "config": PdfRegionImageTextConfig(model="openai/gpt-5.4-mini"),
    }
    first = ImageTextCache(**kwargs)
    pixels = [f"pixels-{index}".encode() for index in range(count)]
    for image in pixels:
        await first.transcribe(image)
    retry = ImageTextCache(**kwargs)
    read = retry.store.download_bytes
    active, peak = 0, 0

    async def counted_read(*args, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0)
            return await read(*args, **kwargs)
        finally:
            active -= 1

    monkeypatch.setattr(retry.store, "download_bytes", counted_read)
    await retry.load({hashlib.sha256(image).hexdigest() for image in pixels})
    for image in pixels:
        await retry.transcribe(image)
    assert len(storage.listings) == 1 and len(storage.reads) == count and len(storage.writes) == count
    assert model.create_chat_completion.await_count == count and peak == min(4, count)


@pytest.mark.parametrize("content", [b"x" * 11, b"x"])
async def test_receipt_read_rejects_oversized_or_truncated_storage_and_closes_stream(storage, content):
    store = cache_module.get_s3_service("contoso")
    key = "knowledge_bases/11111111-1111-4111-8111-111111111111/receipt.json"
    storage.objects[store.bucket_name, key] = content
    if len(content) == 1:
        original_read = storage.get_object

        def truncated(**kwargs):
            response = original_read(**kwargs)
            response["ContentLength"] = 2
            return response

        storage.get_object = truncated
    with pytest.raises(ValueError, match="byte limit|invalid size"):
        await store.download_bytes(key, max_bytes=10)
    assert storage.bodies[-1].closed

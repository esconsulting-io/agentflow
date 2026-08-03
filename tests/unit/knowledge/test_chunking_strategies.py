from __future__ import annotations

import threading

from pydantic import ValidationError
import pytest

from framework.knowledge.chunking import (
    BaseChunker,
    ChunkingConfig,
    ChunkingStrategy,
    DocumentSplitter,
    EnhancedDocument,
    RecursiveChunker,
    extract_chunk_provenance,
    get_supported_chunking_strategies,
    parse_chunking_strategy,
)
from framework.knowledge.constants import MAX_CONFIGURABLE_CHUNK_SIZE
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.metadata_extractor import DocumentMetadata

pytestmark = pytest.mark.unit


def test_character_strategy_uses_fixed_character_windows() -> None:
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.CHARACTER,
            chunk_size=100,
            overlap=0.2,
        )
    )
    text = "abcdefghijklmnopqrstuvwxyz" * 10

    chunks = chunker.chunk_text(text, {"source_file": "letters.txt"})

    assert [chunk.metadata["chunk_position"] for chunk in chunks[:3]] == [0, 80, 160]
    assert all(len(chunk.content) <= 100 for chunk in chunks)
    assert all(chunk.metadata["chunk_strategy"] == "character" for chunk in chunks)


def test_json_strategy_parses_json_objects_before_splitting() -> None:
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.JSON,
            chunk_size=200,
            overlap=0.1,
        )
    )
    text = '{"items":[{"name":"alpha","description":"first"},{"name":"beta","description":"second"}]}'

    chunks = chunker.chunk_text(text, {"source_file": "data.json"})

    assert chunks
    assert all(chunk.metadata["chunk_strategy"] == "json" for chunk in chunks)
    assert all(isinstance(chunk.content, str) for chunk in chunks)
    assert [chunk.metadata["chunk_index"] for chunk in chunks] == list(range(len(chunks)))
    assert all(chunk.metadata["total_chunks"] == len(chunks) for chunk in chunks)


def test_json_strategy_falls_back_for_invalid_json() -> None:
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.JSON,
            chunk_size=300,
            overlap=0.1,
        )
    )
    text = ("not-json but still useful content. " * 80).strip()

    chunks = chunker.chunk_text(text, {"source_file": "broken.json"})

    assert chunks
    assert all(chunk.metadata["chunk_strategy"] == "recursive" for chunk in chunks)


def test_semantic_strategy_requires_real_embedder() -> None:
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.SEMANTIC,
            chunk_size=500,
            overlap=0.1,
        )
    )

    assert isinstance(chunker, RecursiveChunker)


def test_chunking_config_accepts_public_api_chunk_size_limit() -> None:
    assert ChunkingConfig(chunk_size=MAX_CONFIGURABLE_CHUNK_SIZE).chunk_size == MAX_CONFIGURABLE_CHUNK_SIZE

    with pytest.raises(ValidationError):
        ChunkingConfig(chunk_size=MAX_CONFIGURABLE_CHUNK_SIZE + 1)


def test_supported_strategy_metadata_matches_parser() -> None:
    supported = get_supported_chunking_strategies()
    values = [item["value"] for item in supported]

    assert values == [strategy.value for strategy in ChunkingStrategy]
    for value in values:
        assert parse_chunking_strategy(value) == ChunkingStrategy(value)

    with pytest.raises(ValueError):
        parse_chunking_strategy("made-up")


def test_incremental_file_chunking_uses_full_ingestion_quality_defaults() -> None:
    kb = KnowledgeBase(
        name="incremental-config",
        description="",
        source_paths=["source.txt"],
        source_type="file",
        chunk_size=512,
        chunking_strategy="recursive",
    )
    content = (
        "Project Iris current audit exports are retained for ninety days. "
        "The replacement policy identifier is IRIS-NEW-90."
    )

    full_ingestion = DocumentSplitter.create_chunker(kb._create_source().chunking_config)
    incremental = DocumentSplitter.create_chunker(kb._create_chunking_config())

    assert len(full_ingestion.chunk_text(content, {"source_file": "source.txt"})) == 1
    assert len(incremental.chunk_text(content, {"source_file": "source.txt"})) == 1


def _document_metadata(page_count: int | None) -> DocumentMetadata:
    return DocumentMetadata(
        file_name="doc.pdf",
        file_path="/tmp/doc.pdf",
        file_type="pdf",
        file_size=0,
        file_extension=".pdf",
        page_count=page_count,
    )


def test_extract_chunk_provenance_skips_page_for_empty_text() -> None:
    metadata = _document_metadata(page_count=3)

    provenance = extract_chunk_provenance("", chunk_start=0, chunk_end=0, document_metadata=metadata)

    assert provenance["page_number"] is None


@pytest.mark.parametrize(
    ("page_count", "text_length", "chunk_start"),
    [
        (2, 100, 0),  # first page
        (2, 100, 49),  # last char of page 1
        (2, 100, 50),  # first char of page 2
        (2, 100, 60),  # mid page 2
        (4, 200, 130),  # interior page in a longer doc
        (3, 90, 1000),  # position past EOF clamps to last page
    ],
)
def test_extract_chunk_provenance_estimates_page_for_non_empty_text(
    page_count: int, text_length: int, chunk_start: int
) -> None:
    metadata = _document_metadata(page_count=page_count)
    text = "a" * text_length

    provenance = extract_chunk_provenance(
        text, chunk_start=chunk_start, chunk_end=chunk_start, document_metadata=metadata
    )

    # Page estimate must follow the documented derivation, capped at page_count,
    # so the test catches a changed formula (off-by-one, wrong divisor, missing
    # cap) — not merely a changed constant.
    chars_per_page = text_length / page_count
    expected_page = min(int(chunk_start / chars_per_page) + 1, page_count)
    assert provenance["page_number"] == expected_page


@pytest.mark.asyncio
async def test_chunk_text_with_metadata_ingests_empty_text_with_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty extracted text with a known page_count must not raise ZeroDivisionError."""
    metadata = _document_metadata(page_count=5)

    async def _fake_extract(*_args, **_kwargs) -> DocumentMetadata:
        return metadata

    monkeypatch.setattr(
        "framework.knowledge.chunking.metadata_extractor.extract_metadata",
        _fake_extract,
    )

    class _SingleChunkChunker(BaseChunker):
        def chunk_text(self, text: str, metadata: dict | None = None) -> list[EnhancedDocument]:
            return [EnhancedDocument(id="chunk-0", content="", metadata={"chunk_position": 0})]

    chunker = _SingleChunkChunker()

    chunks = await chunker.chunk_text_with_metadata("", file_path="/tmp/empty.pdf")

    assert chunks[0].metadata["page_number"] is None


@pytest.mark.asyncio
async def test_chunk_text_with_metadata_runs_sync_chunker_off_event_loop() -> None:
    event_loop_thread = threading.get_ident()

    class RecordingChunker(BaseChunker):
        worker_thread: int | None = None

        def chunk_text(self, text: str, metadata: dict | None = None) -> list[EnhancedDocument]:
            self.worker_thread = threading.get_ident()
            return [EnhancedDocument(id="chunk-1", content=text, metadata=metadata or {})]

    chunker = RecordingChunker()

    chunks = await chunker.chunk_text_with_metadata("hello", metadata={"source_file": "note.txt"})

    assert chunks[0].content == "hello"
    assert chunker.worker_thread is not None
    assert chunker.worker_thread != event_loop_thread

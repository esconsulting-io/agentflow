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
    get_supported_chunking_strategies,
    parse_chunking_strategy,
)
from framework.knowledge.constants import MAX_CONFIGURABLE_CHUNK_SIZE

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

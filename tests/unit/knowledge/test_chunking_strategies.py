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
    LengthFunction,
    RecursiveChunker,
    extract_chunk_provenance,
    get_supported_chunking_strategies,
    parse_chunking_strategy,
)
from framework.knowledge.constants import MAX_CONFIGURABLE_CHUNK_SIZE
from framework.knowledge.metadata_extractor import DocumentMetadata
from tests.fixtures.knowledge_bases import make_knowledge_base


def test_character_strategy_uses_fixed_character_windows() -> None:
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.CHARACTER,
            length_function=LengthFunction.CHARACTER,
            chunk_size=100,
            overlap=0.2,
        )
    )
    text = "abcdefghijklmnopqrstuvwxyz" * 10

    chunks = chunker.chunk_text(text, {"source_file": "letters.txt"})

    assert [chunk.metadata["chunk_position"] for chunk in chunks[:3]] == [0, 80, 160]
    assert all(len(chunk.content) <= 100 for chunk in chunks)
    assert all(chunk.metadata["chunk_strategy"] == "character" for chunk in chunks)


def test_token_strategy_uses_chonkie_windows_and_native_offsets() -> None:
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.TOKEN,
            chunk_size=120,
            max_tokens_per_chunk=120,
            overlap=0.2,
            add_document_context=False,
        )
    )
    text = " ".join(f"token-{index}" for index in range(240))

    chunks = chunker.chunk_text(text, {"source_file": "tokens.txt"})

    assert len(chunks) > 1
    assert all(chunk.token_count <= 120 for chunk in chunks)
    assert all(chunk.metadata["chunk_strategy"] == "token_aware" for chunk in chunks)
    for chunk in chunks:
        start = chunk.metadata["chunk_position"]
        end = chunk.metadata["chunk_end_position"]
        assert text[start:end] == chunk.content
        assert end - start == chunk.character_count

    positions = [chunk.metadata["chunk_position"] for chunk in chunks]
    assert positions == sorted(positions)
    assert positions[1] < chunks[0].metadata["chunk_end_position"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strategy,filename,content",
    [
        (
            ChunkingStrategy.JSON,
            "data.json",
            '{"items":[{"name":"alpha","description":"first"},{"name":"βeta","description":"second"}]}',
        ),
        (
            ChunkingStrategy.HTML,
            "manual.txt",
            "<h1>Manual</h1>\r\n<p>Complete setup.</p>\r\n<h2>Limits</h2>\r\n<p>Preserve every limit.</p>",
        ),
    ],
)
async def test_structured_file_chunking_preserves_chunks_in_owned_worker(
    tmp_path, monkeypatch, strategy, filename, content
):
    from framework.knowledge.chunking import ChunkingOverrides, resolve_chunking_config
    from framework.knowledge.sources.file import FileKnowledgeSource
    from framework.knowledge.utils import get_document_type_from_extension

    path = tmp_path / filename
    path.write_text(content, encoding="utf-8")
    overrides = ChunkingOverrides(strategy=strategy, chunk_size=200, overlap=0.1)
    config = resolve_chunking_config(get_document_type_from_extension(str(path)), overrides)
    chunker = DocumentSplitter.create_chunker(config)
    expected = chunker.chunk_text(content.replace("\r\n", "\n"), {"source_file": str(path)})
    raw_expected = chunker.chunk_text(content, {"source_file": str(path)})

    def refuse_host_parsing(*_args, **_kwargs):
        pytest.fail("Untrusted structural parsing ran in the host process")

    monkeypatch.setattr(type(chunker), "chunk_text", refuse_host_parsing)
    source = FileKnowledgeSource([str(path)], overrides)
    actual = [document async for document in source.load()]
    assert [(document.id, document.content) for document in actual] == [
        (document.id, document.content) for document in expected
    ]
    for document, reference in zip(actual, expected, strict=True):
        for key, value in reference.metadata.items():
            assert document.metadata[key] == value
        assert document.metadata["token_count"] == reference.token_count
        assert document.metadata["character_count"] == reference.character_count
        assert document.metadata["prev_chunk_id"] == (
            expected[reference.chunk_index - 1].id if reference.chunk_index else None
        )
        assert document.metadata["next_chunk_id"] == (
            expected[reference.chunk_index + 1].id if reference.chunk_index + 1 < len(expected) else None
        )

    if strategy is ChunkingStrategy.HTML:
        # File ingestion normalizes newlines; direct async callers retain their
        # original source coordinates, including CRLF byte sequences.
        raw = await chunker.chunk_text_with_metadata(content, {"source_file": str(path)})
        assert [chunk.metadata.get("chunk_position") for chunk in raw] == [
            chunk.metadata.get("chunk_position") for chunk in raw_expected
        ]
        assert [chunk.content for chunk in raw] == [chunk.content for chunk in raw_expected]


@pytest.mark.asyncio
async def test_isolated_json_chunking_preserves_invalid_document_error():
    from framework.knowledge.exceptions import ChunkingError

    chunker = DocumentSplitter.create_chunker(ChunkingConfig(strategy=ChunkingStrategy.JSON))
    with pytest.raises(ChunkingError) as error:
        await chunker.chunk_text_with_metadata("not JSON", {"source_file": "fixture.json"})
    assert error.value.chunking_strategy == "json"
    assert str(error.value) == (
        "'fixture.json' is not valid JSON, so the JSON chunking strategy cannot split it: "
        "Expecting value: line 1 column 1 (char 0)"
    )


def test_character_strategy_windows_count_the_configured_unit() -> None:
    """``chunk_size`` means tokens for a token-measured config, as it does for every other strategy."""
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(strategy=ChunkingStrategy.CHARACTER, chunk_size=100, overlap=0.2)
    )
    text = " ".join(f"token-{index}" for index in range(400))

    chunks = chunker.chunk_text(text, {"source_file": "tokens.txt"})

    assert len(chunks) > 1
    assert max(chunk.token_count for chunk in chunks) == 100
    for chunk in chunks:
        start = chunk.metadata["chunk_position"]
        assert text[start : chunk.metadata["chunk_end_position"]] == chunk.content


def test_chunking_config_accepts_public_api_chunk_size_limit() -> None:
    assert ChunkingConfig(chunk_size=MAX_CONFIGURABLE_CHUNK_SIZE).chunk_size == MAX_CONFIGURABLE_CHUNK_SIZE

    with pytest.raises(ValidationError):
        ChunkingConfig(chunk_size=MAX_CONFIGURABLE_CHUNK_SIZE + 1)


def test_chunking_config_rejects_unknown_fields() -> None:
    """A misspelled knob (e.g. the long-gone ``chunk_overlap``) must fail loudly,
    not silently run with the defaults."""
    with pytest.raises(ValidationError):
        ChunkingConfig(chunk_size=500, chunk_overlap=50)


def test_supported_strategy_metadata_matches_parser() -> None:
    supported = get_supported_chunking_strategies()
    values = [item["value"] for item in supported]

    assert values == [strategy.value for strategy in ChunkingStrategy]
    for value in values:
        assert parse_chunking_strategy(value) == ChunkingStrategy(value)

    assert parse_chunking_strategy(None) is None
    for spelling in ("made-up", "Recursive", " recursive", "auto", ""):
        with pytest.raises(ValueError):
            parse_chunking_strategy(spelling)


def test_incremental_file_chunking_uses_full_ingestion_config() -> None:
    kb = make_knowledge_base(
        name="incremental-config",
        description="",
        source_paths=["source.txt"],
        source_type="file",
        chunk_size=512,
        chunking_strategy="recursive",
    )

    # Full ingestion and the incremental path both chunk through
    # FileKnowledgeSource, which resolves per-file configs from the same
    # KB-level overrides.
    assert kb._create_source().chunking_overrides == kb._chunking_overrides()


# Tiny page 1, huge page 2: a char-proportional estimate would place early
# page-2 chunks on page 1, so these tests catch any fabricated derivation.
_PAGE_MARKED_TEXT = "\n\n--- Page 1 ---\n\nA.\n\n--- Page 2 ---\n\n" + ("word " * 1000)


def test_extract_chunk_provenance_derives_page_from_nearest_preceding_marker() -> None:
    early_page_two = _PAGE_MARKED_TEXT.index("word ")

    provenance = extract_chunk_provenance(_PAGE_MARKED_TEXT, chunk_start=early_page_two, chunk_end=early_page_two + 50)

    assert provenance["page_number"] == 2


def test_extract_chunk_provenance_uses_first_marker_before_any_marker() -> None:
    provenance = extract_chunk_provenance(_PAGE_MARKED_TEXT, chunk_start=0, chunk_end=10)

    assert provenance["page_number"] == 1


def _multi_page_text() -> str:
    """Three marked pages with distinctive bodies, like the PDF reader emits."""
    pages = []
    for page in range(1, 4):
        body = " ".join(f"page{page}-word{index}" for index in range(300))
        pages.append(f"\n\n--- Page {page} ---\n\n{body}")
    return "\n".join(pages)


def _true_page(text: str, position: int) -> int:
    """Ground-truth page: the highest page whose marker starts at or before position."""
    return max(
        (page for page in (1, 2, 3) if text.index(f"--- Page {page} ---") <= position),
        default=1,
    )


def test_recursive_chunk_positions_survive_overlap() -> None:
    """Overlapping chunks start before the previous chunk ends; positions must not drift."""
    text = _multi_page_text()
    chunker = RecursiveChunker(ChunkingConfig(chunk_size=300, overlap=0.2, min_tokens_per_chunk=1))

    chunks = chunker.chunk_text(text, {"source_file": "doc.pdf"})

    assert len(chunks) > 3
    for chunk in chunks:
        position = chunk.metadata["chunk_position"]
        assert text[position : position + len(chunk.content)] == chunk.content


@pytest.mark.asyncio
async def test_page_attribution_survives_overlap_and_document_context() -> None:
    """The '[Document: ...]' context prefix rewrites chunk text; page attribution must
    still track each chunk's verbatim position in the source."""
    text = _multi_page_text()
    chunker = RecursiveChunker(ChunkingConfig(chunk_size=300, overlap=0.2, min_tokens_per_chunk=1))

    chunks = await chunker.chunk_text_with_metadata(text, metadata={"source_file": "doc.pdf", "title": "Ops Guide"})

    assert len(chunks) > 3
    prefix = "[Document: Ops Guide]\n\n"
    cursor = 0
    pages = []
    for chunk in chunks:
        body = chunk.content.removeprefix(prefix)
        assert body != chunk.content, "context prefix missing from chunk"
        true_start = text.index(body, cursor)
        cursor = true_start + 1
        assert chunk.metadata["chunk_position"] == true_start
        assert chunk.metadata["page_number"] == _true_page(text, true_start)
        pages.append(chunk.metadata["page_number"])
    assert set(pages) == {1, 2, 3}


def test_extract_chunk_provenance_omits_page_for_unmarked_text() -> None:
    provenance = extract_chunk_provenance("plain text without any page markers", chunk_start=0, chunk_end=10)

    assert "page_number" not in provenance


@pytest.mark.asyncio
async def test_chunk_text_with_metadata_omits_page_for_unmarked_document() -> None:
    metadata = DocumentMetadata(
        file_name="doc.pdf",
        file_path="/tmp/doc.pdf",
        file_type="pdf",
        file_size=0,
        file_extension=".pdf",
        page_count=5,
    )

    class _SingleChunkChunker(BaseChunker):
        strategy_name = "single"

        def chunk_text(self, text: str, metadata: dict | None = None) -> list[EnhancedDocument]:
            return [EnhancedDocument(id="chunk-0", content="", metadata={"chunk_position": 0})]

    chunks = await _SingleChunkChunker().chunk_text_with_metadata("", document_metadata=metadata)

    # page_count alone must not fabricate a page number for markerless text.
    assert "page_number" not in chunks[0].metadata


@pytest.mark.asyncio
async def test_chunk_text_with_metadata_runs_sync_chunker_off_event_loop() -> None:
    event_loop_thread = threading.get_ident()

    class RecordingChunker(BaseChunker):
        strategy_name = "recording"
        worker_thread: int | None = None

        def chunk_text(self, text: str, metadata: dict | None = None) -> list[EnhancedDocument]:
            self.worker_thread = threading.get_ident()
            return [EnhancedDocument(id="chunk-1", content=text, metadata=metadata or {})]

    chunker = RecordingChunker()

    chunks = await chunker.chunk_text_with_metadata("hello", metadata={"source_file": "note.txt"})

    assert chunks[0].content == "hello"
    assert chunker.worker_thread is not None
    assert chunker.worker_thread != event_loop_thread

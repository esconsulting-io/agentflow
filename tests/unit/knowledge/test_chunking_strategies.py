from __future__ import annotations

import asyncio
import json
import re
import threading

from pydantic import ValidationError
import pytest

from framework.knowledge import chunking
from framework.knowledge.chunking import (
    BaseChunker,
    ChunkingConfig,
    ChunkingStrategy,
    DocumentSplitter,
    EnhancedDocument,
    LengthFunction,
    RecursiveChunker,
    extract_chunk_provenance,
    get_document_type_config,
    get_supported_chunking_strategies,
    parse_chunking_strategy,
)
from framework.knowledge.constants import MAX_CONFIGURABLE_CHUNK_SIZE
from framework.knowledge.metadata_extractor import DocumentMetadata
from framework.utils.token_count import count_text_tokens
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


_EMBEDDING_INPUT_TOKEN_LIMIT = 8192  # amazon.titan-embed-text-v2:0 rejects larger inputs with a 400.


def _json_chunker_from_document_type_defaults() -> BaseChunker:
    return DocumentSplitter.create_chunker(get_document_type_config("json"))


def test_json_strategy_splits_a_large_nested_list_into_embeddable_chunks() -> None:
    """A list inside an object stayed one chunk larger than the embedder accepts."""
    documents = [{"id": f"doc-{i}", "body": f"Body sentence number {i}. " * 60} for i in range(45)]
    text = json.dumps({"metadata": {"name": "Support knowledge"}, "documents": documents})
    assert count_text_tokens(text) > _EMBEDDING_INPUT_TOKEN_LIMIT
    chunker = _json_chunker_from_document_type_defaults()

    chunks = chunker.chunk_text(text, {"source_file": "support.json"})

    assert len(chunks) > 1
    assert max(count_text_tokens(chunk.content) for chunk in chunks) <= chunker.config.max_tokens_per_chunk
    for chunk in chunks:
        json.loads(chunk.content)
    indexed_ids = {doc_id for chunk in chunks for doc_id in re.findall(r"doc-\d+", chunk.content)}
    assert indexed_ids == {f"doc-{i}" for i in range(45)}


@pytest.mark.parametrize("top_level_array", [False, True])
def test_json_strategy_handles_a_leading_utf8_bom(top_level_array: bool) -> None:
    documents = [{"id": f"doc-{i}", "body": "café 汉字 " * 40} for i in range(40)]
    text = json.dumps(documents if top_level_array else {"documents": documents}, ensure_ascii=False)
    chunker = _json_chunker_from_document_type_defaults()
    metadata = {"source_file": "bom.json"}

    chunks = chunker.chunk_text("\ufeff" + text, metadata)

    assert len(chunks) > 1
    assert [chunk.content for chunk in chunks] == [chunk.content for chunk in chunker.chunk_text(text, metadata)]
    assert any("café 汉字" in chunk.content for chunk in chunks)


def test_json_strategy_splits_a_single_oversized_string_value_as_text() -> None:
    """The JSON splitter cannot break one scalar, so a long string must be split as text to stay embeddable."""
    text = json.dumps({"body": " ".join(f"word{i}" for i in range(6000))})
    chunker = _json_chunker_from_document_type_defaults()

    chunks = chunker.chunk_text(text, {"source_file": "long.json"})

    assert len(chunks) > 1
    assert max(count_text_tokens(chunk.content) for chunk in chunks) <= chunker.config.max_tokens_per_chunk
    assert "word0" in chunks[0].content
    assert "word5999" in chunks[-1].content
    # Re-split pieces overlap so text spanning a boundary stays retrievable from either side.
    assert chunks[0].content.rsplit(" ", 1)[-1] in chunks[1].content


def test_json_strategy_splits_deeply_nested_json_as_text() -> None:
    """Nesting past the JSON splitter's recursion depth must not fail the file."""
    depth = 600
    text = '{"a":' * depth + json.dumps(" ".join(f"word{i}" for i in range(4000))) + "}" * depth
    chunker = _json_chunker_from_document_type_defaults()

    chunks = chunker.chunk_text(text, {"source_file": "deep.json"})

    assert len(chunks) > 1
    assert max(count_text_tokens(chunk.content) for chunk in chunks) <= chunker.config.max_tokens_per_chunk
    assert "word0" in chunks[0].content
    assert "word3999" in chunks[-1].content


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


@pytest.mark.parametrize("offset", [-1, 0, 1])
@pytest.mark.parametrize("marker_index", [0, 1, 2])
def test_extract_chunk_provenance_uses_marker_positions(offset: int, marker_index: int) -> None:
    # Page labels need not increase; a chunk spanning markers belongs to its start page.
    text = "preface\n--- Page 7 ---\na\n--- Page 3 ---\nb\n--- Page 11 ---\nc"
    positions = [match.start() for match in re.finditer(r"^--- Page", text, re.MULTILINE)]
    start = positions[marker_index] + offset
    expected_page = [7, 3, 11][max(0, marker_index - (offset < 0))]

    assert extract_chunk_provenance(text, start, len(text)) == {
        "chunk_position": start,
        "chunk_end_position": len(text),
        "chunk_length": len(text) - start,
        "page_number": expected_page,
    }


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


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [False, True])
async def test_provenance_scans_document_once_without_blocking_event_loop(
    monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    text = "word " * 3200
    if marked:
        text = "--- Page 7 ---\n" + text + "\n--- Page 3 ---\n" + text
    pattern = chunking._PAGE_MARKER_RE
    loop = asyncio.get_running_loop()
    heartbeat = threading.Event()
    scanned_characters = 0
    progressed_during_scan = False

    class ObservedPageMarkers:
        def finditer(self, source: str):
            nonlocal scanned_characters, progressed_during_scan
            scanned_characters += len(source)
            if scanned_characters == len(source):
                # Hold the real scan until the loop services another callback. The timeout
                # only prevents a regressed, blocked loop from deadlocking the test.
                loop.call_soon_threadsafe(heartbeat.set)
                progressed_during_scan = heartbeat.wait(timeout=2)
            return pattern.finditer(source)

    monkeypatch.setattr(chunking, "_PAGE_MARKER_RE", ObservedPageMarkers())
    chunker = DocumentSplitter.create_chunker(
        ChunkingConfig(
            strategy=ChunkingStrategy.CHARACTER, length_function=LengthFunction.CHARACTER, chunk_size=256, overlap=0
        )
    )
    chunks = await chunker.chunk_text_with_metadata(text, metadata={"source_file": "guide.txt"})

    assert progressed_during_scan, "provenance blocked the event loop"
    assert scanned_characters == len(text), "document rescanned for each chunk"
    assert len(chunks) == (len(text) + 255) // 256
    for index, chunk in enumerate(chunks):
        start = index * 256
        end = min(start + 256, len(text))
        assert chunk.content == text[start:end]
        assert chunk.metadata == {
            "source_file": "guide.txt",
            "chunk_strategy": "character",
            "chunk_index": index,
            "total_chunks": len(chunks),
            "chunk_position": start,
            "chunk_end_position": end,
            "chunk_length": end - start,
            "prev_chunk_id": chunks[index - 1].id if index else None,
            "next_chunk_id": chunks[index + 1].id if index + 1 < len(chunks) else None,
            **({"page_number": 7 if start < text.index("--- Page 3 ---") else 3} if marked else {}),
        }

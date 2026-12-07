from abc import ABC, abstractmethod
import asyncio
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from importlib import metadata as importlib_metadata
import json
import os
import re
import threading
from typing import Any, cast

from langchain_text_splitters import (
    HTMLHeaderTextSplitter,
    Language,
    MarkdownHeaderTextSplitter,
    RecursiveCharacterTextSplitter,
    RecursiveJsonSplitter,
)
from pydantic import BaseModel, ConfigDict, Field
import yaml

from framework.document_parsing.native_parser import NativeDocumentParseError, run_native_parser_bytes
from framework.document_parsing.parser_transport import encode_result
from framework.knowledge.base.document import Document
from framework.knowledge.constants import (
    DEFAULT_CHUNK_SIZE,
    MAX_CONFIGURABLE_CHUNK_SIZE,
    MIN_CONFIGURABLE_CHUNK_SIZE,
    SEMANTIC_BOUNDARY_MODEL,
    SEMANTIC_BOUNDARY_MODEL_IGNORE_PATTERNS,
    SEMANTIC_BOUNDARY_MODEL_REVISION,
)
from framework.knowledge.exceptions import ChunkingError
from framework.knowledge.metadata_extractor import DocumentMetadata
from framework.logging.enhanced_logger import get_logger
from framework.utils.token_count import count_text_tokens, fixed_tokenizer

# Page markers emitted by the PDF reader (framework/knowledge/sources/pdf.py).
_PAGE_MARKER_RE = re.compile(r"^--- Page (\d+) ---$", re.MULTILINE)

logger = get_logger()


def extract_chunk_provenance(text: str, chunk_start: int, chunk_end: int) -> dict[str, Any]:
    """Extract positional information for a chunk within a document.

    ``page_number`` is derived from the nearest ``--- Page N ---`` marker
    preceding the chunk (the PDF reader embeds these in extracted text).
    Documents without markers get no ``page_number`` at all — a fabricated
    estimate is worse than absence for citations.
    """
    return _extract_chunk_provenance(_find_page_markers(text), chunk_start, chunk_end)


def _find_page_markers(text: str) -> list[tuple[int, int]]:
    """Scan a document once for its ``(position, page_number)`` page markers, in source order."""
    return [(marker.start(), int(marker.group(1))) for marker in _PAGE_MARKER_RE.finditer(text)]


def _extract_chunk_provenance(page_markers: list[tuple[int, int]], chunk_start: int, chunk_end: int) -> dict[str, Any]:
    provenance: dict[str, Any] = {
        "chunk_position": chunk_start,
        "chunk_end_position": chunk_end,
        "chunk_length": chunk_end - chunk_start,
    }
    if page_markers:
        marker_index = bisect_right(page_markers, chunk_start, key=lambda marker: marker[0]) - 1
        # A chunk before the first marker belongs to the first marker's page.
        provenance["page_number"] = page_markers[max(0, marker_index)][1]
    return provenance


class ChunkingStrategy(str, Enum):
    """Available chunking strategies."""

    RECURSIVE = "recursive"
    CHARACTER = "character"
    MARKDOWN = "markdown"
    HTML = "html"
    CODE = "code"
    JSON = "json"
    TOKEN = "token"
    SEMANTIC = "semantic"


_SUPPORTED_CHUNKING_STRATEGIES: tuple[dict[str, Any], ...] = (
    {
        "value": ChunkingStrategy.RECURSIVE.value,
        "label": "Recursive",
        "description": "General-purpose paragraph, sentence, and word splitting. Best default for mixed text.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.CHARACTER.value,
        "label": "Character",
        "description": (
            "Fixed-size windows of chunk-size units with overlap, cut at exact positions. Useful for uniform "
            "logs, CSV, and plain text."
        ),
        "available": True,
    },
    {
        "value": ChunkingStrategy.MARKDOWN.value,
        "label": "Markdown-aware",
        "description": "Splits on Markdown headers first, then recursively splits oversized sections.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.HTML.value,
        "label": "HTML-aware",
        "description": "Splits on h1/h2/h3 structure first, then recursively splits oversized sections.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.CODE.value,
        "label": "Code-aware",
        "description": (
            "Splits on class and function boundaries for the file's language, then on blank lines. "
            "Files without a recognized language split on blank lines and lines."
        ),
        "available": True,
    },
    {
        "value": ChunkingStrategy.JSON.value,
        "label": "JSON-aware",
        "description": (
            "Parses JSON and splits by object and array structure up to the chunk size, never past the token "
            "limit. Invalid JSON fails the file. Structural JSON chunks do not overlap."
        ),
        "available": True,
    },
    {
        "value": ChunkingStrategy.TOKEN.value,
        "label": "Token-aware",
        "description": "Uses token counts for LLM context limits while preserving text boundaries.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.SEMANTIC.value,
        "label": "Semantic",
        "description": (
            "Splits where a small local embedding model detects topic shifts. Best boundaries for "
            "mixed prose; indexing runs that model over every sentence (CPU-only, no API cost, "
            "slower than recursive). Semantic chunks do not overlap."
        ),
        "available": True,
    },
)


def get_supported_chunking_strategies() -> list[dict[str, Any]]:
    """Return UI/API metadata for every selectable chunking strategy."""
    return [dict(item) for item in _SUPPORTED_CHUNKING_STRATEGIES]


def parse_chunking_strategy(name: str | None) -> ChunkingStrategy | None:
    """Parse a chunking strategy name exactly; ``None`` means each document type's default strategy.

    Raises ValueError for any other spelling, including case or whitespace variants.
    """
    if name is None:
        return None
    try:
        return ChunkingStrategy(name)
    except ValueError as exc:
        valid = ", ".join(strategy.value for strategy in ChunkingStrategy)
        raise ValueError(f"Invalid chunking_strategy '{name}'. Valid values: {valid}") from exc


class LengthFunction(str, Enum):
    """How to measure chunk length."""

    CHARACTER = "character"
    TOKEN = "token"
    WORD = "word"


class ChunkingConfig(BaseModel):
    """Configuration for document chunking."""

    # Reject unknown knobs: a misspelled field (e.g. the long-gone
    # ``chunk_overlap``) must fail loudly, not silently fall back to defaults.
    model_config = ConfigDict(extra="forbid")

    # Strategy selection
    strategy: ChunkingStrategy = ChunkingStrategy.RECURSIVE
    length_function: LengthFunction = LengthFunction.TOKEN

    # Size configuration
    chunk_size: int = Field(default=DEFAULT_CHUNK_SIZE, ge=MIN_CONFIGURABLE_CHUNK_SIZE, le=MAX_CONFIGURABLE_CHUNK_SIZE)

    # Overlap as a fraction of the resolved chunk size (0.15 = 15%).
    overlap: float = Field(default=0.15, ge=0.0, lt=1.0)

    # Quality controls
    min_tokens_per_chunk: int = Field(default=50, ge=1)
    max_tokens_per_chunk: int = Field(default=1500, ge=10)
    merge_small_chunks: bool = True

    add_document_context: bool = True


class EnhancedDocument(Document):
    """Document with enhanced chunking metadata."""

    id: str  # Add id field  # type: ignore[reportGeneralTypeIssues]
    token_count: int | None = None
    character_count: int | None = None
    chunk_index: int = Field(0, description="Index if this is a chunk of a larger document")
    total_chunks: int = 0
    document_metadata: DocumentMetadata | None = None


@dataclass(frozen=True)
class _ChunkSpan:
    """One chunk's text plus its character span in the source text when the span is known."""

    content: str
    start: int | None
    end: int | None = None
    metadata: dict[str, Any] | None = None


def _document_metadata_fields(document_metadata: DocumentMetadata) -> dict[str, Any]:
    return {
        "document_title": document_metadata.title,
        "document_author": document_metadata.author,
        "document_type": document_metadata.file_type,
        "file_size": document_metadata.file_size,
        "created_date": document_metadata.created_date.isoformat() if document_metadata.created_date else None,
        "modified_date": document_metadata.modified_date.isoformat() if document_metadata.modified_date else None,
        "word_count": document_metadata.word_count,
        "language": document_metadata.language,
        "headers": document_metadata.headers,
        "keywords": document_metadata.keywords,
        "llm_summary": document_metadata.summary,
    }


def _first_line(chunk: str) -> str:
    """Search key for chunks whose splitter rewrites line joins: the chunk's first non-blank line."""
    for line in chunk.splitlines():
        if line.strip():
            return line.strip()[:80]
    return ""


def _verbatim_prefix(chunk: str) -> str:
    return chunk[:80]


def _locate_chunks(text: str, chunks: list[str], search_key: Callable[[str], str]) -> list[int | None]:
    """Locate each chunk in the source text, in order.

    Chunks overlap, so the next chunk usually starts *before* the previous one
    ends — the search cursor advances one character past each found start,
    never past the whole chunk. A chunk that cannot be found gets no position
    rather than a guessed one.
    """
    positions: list[int | None] = []
    cursor = 0
    for chunk in chunks:
        key = search_key(chunk)
        found = text.find(key, cursor) if key else -1
        if found == -1:
            positions.append(None)
            continue
        positions.append(found)
        cursor = found + 1
    return positions


def _decorate_chunks(
    text: str, chunks: list[EnhancedDocument], document_metadata: DocumentMetadata | None
) -> list[EnhancedDocument]:
    """Attach document metadata, neighbour links and provenance, scanning ``text`` for page markers once."""
    page_markers = _find_page_markers(text) if chunks else []
    for i, chunk in enumerate(chunks):
        if document_metadata is not None:
            chunk.document_metadata = document_metadata
            chunk.metadata = {**chunk.metadata, **_document_metadata_fields(document_metadata)}
        chunk.metadata["prev_chunk_id"] = chunks[i - 1].id if i > 0 else None
        chunk.metadata["next_chunk_id"] = chunks[i + 1].id if i < len(chunks) - 1 else None

        chunk_start = chunk.metadata.get("chunk_position")
        if chunk_start is not None:
            chunk_end = chunk.metadata.get("chunk_end_position", chunk_start + len(chunk.content))
            chunk.metadata.update(_extract_chunk_provenance(page_markers, chunk_start, chunk_end))
    return chunks


class BaseChunker(ABC):
    """Base class for all chunking strategies."""

    strategy_name: str

    def __init__(self, config: ChunkingConfig | None = None, **kwargs):
        self.config = config if config is not None else ChunkingConfig(**kwargs)
        self._use_token_counting = self.config.length_function == LengthFunction.TOKEN

    @abstractmethod
    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        """Split text into chunks; every chunk whose source span is known records ``chunk_position``."""

    async def chunk_text_with_metadata(
        self,
        text: str,
        metadata: dict[str, Any] | None = None,
        document_metadata: DocumentMetadata | None = None,
    ) -> list[EnhancedDocument]:
        """Chunk text off the event loop and attach document metadata and positional provenance.

        ``document_metadata`` is extracted once per document by the caller, so every segment
        of a paged document (PDF pages, slides) carries the same document-level values.
        """
        # Only code-owned structural parsers cross the fixed worker protocol; custom chunkers keep their contract.
        if type(self) in (JsonChunker, HtmlChunker):
            try:
                result = await run_native_parser_bytes(
                    "structured_chunks",
                    text.encode("utf-8"),
                    config=self.config.model_dump(mode="json"),
                    metadata=encode_result(metadata),
                )
            except (NativeDocumentParseError, TimeoutError) as exc:
                raise ChunkingError(
                    "Document chunking exceeded its resource limits or failed. Check the file and retry.",
                    chunking_strategy=self.config.strategy.value,
                ) from exc
            chunks = [EnhancedDocument.model_validate(chunk) for chunk in result]
            return await asyncio.to_thread(_decorate_chunks, text, chunks, document_metadata)
        return await asyncio.to_thread(self._chunk_and_decorate, text, metadata, document_metadata)

    def _chunk_and_decorate(
        self, text: str, metadata: dict[str, Any] | None, document_metadata: DocumentMetadata | None
    ) -> list[EnhancedDocument]:
        """Chunk and decorate in one worker-thread call, keeping both off the event loop."""
        return _decorate_chunks(text, self.chunk_text(text, metadata), document_metadata)

    def _get_length_function(self) -> Callable[[str], int]:
        """Get the appropriate length function based on configuration."""
        if self._use_token_counting:
            return count_text_tokens
        if self.config.length_function == LengthFunction.WORD:
            return lambda x: len(x.split())
        return len

    def _calculate_overlap(self, chunk_size: int) -> int:
        """Absolute overlap for a chunk size; ``config.overlap`` is a fraction (0.15 = 15%)."""
        return int(chunk_size * self.config.overlap)

    def _recursive_splitter(self, separators: list[str]) -> RecursiveCharacterTextSplitter:
        return RecursiveCharacterTextSplitter(
            chunk_size=self.config.chunk_size,
            chunk_overlap=self._calculate_overlap(self.config.chunk_size),
            length_function=self._get_length_function(),
            separators=separators,
            keep_separator=True,
        )

    def _add_document_context(self, chunks: list[str], metadata: dict[str, Any] | None = None) -> list[str]:
        """Add document context to chunks if enabled."""
        if not self.config.add_document_context or not metadata:
            return chunks

        context_parts = []
        if metadata.get("title"):
            context_parts.append(f"Document: {metadata['title']}")
        if metadata.get("section"):
            context_parts.append(f"Section: {metadata['section']}")

        if context_parts:
            context = " | ".join(context_parts)
            return [f"[{context}]\n\n{chunk}" for chunk in chunks]

        return chunks

    def _merge_small_chunks(self, chunks: list[tuple[int | None, str]]) -> list[tuple[int | None, str]]:
        """Merge adjacent small chunks to meet minimum token requirements.

        Operates on ``(position, text)`` pairs; a merged chunk keeps the
        position of its first constituent.
        """
        if not self.config.merge_small_chunks or not self._use_token_counting:
            return chunks

        merged_chunks: list[tuple[int | None, str]] = []
        current_start: int | None = 0
        current_chunk = ""
        current_tokens = 0

        for chunk_start, chunk in chunks:
            chunk_tokens = count_text_tokens(chunk)

            if not current_chunk:
                current_start, current_chunk, current_tokens = chunk_start, chunk, chunk_tokens
                continue

            if current_tokens + chunk_tokens > self.config.max_tokens_per_chunk:
                merged_chunks.append((current_start, current_chunk))
                current_start, current_chunk, current_tokens = chunk_start, chunk, chunk_tokens
                continue

            if current_tokens < self.config.min_tokens_per_chunk:
                current_chunk = current_chunk + "\n\n" + chunk
                current_tokens = count_text_tokens(current_chunk)
            else:
                merged_chunks.append((current_start, current_chunk))
                current_start, current_chunk, current_tokens = chunk_start, chunk, chunk_tokens

        if current_chunk:
            merged_chunks.append((current_start, current_chunk))

        return merged_chunks

    def _build_documents(self, spans: list[_ChunkSpan], metadata: dict[str, Any] | None) -> list[EnhancedDocument]:
        """The one place a chunk list becomes ``EnhancedDocument`` objects."""
        base_metadata = metadata or {}
        source_file = base_metadata.get("source_file", "unknown")
        total = len(spans)
        documents = []
        for index, span in enumerate(spans):
            chunk_metadata: dict[str, Any] = {
                **base_metadata,
                **(span.metadata or {}),
                "chunk_strategy": self.strategy_name,
                "chunk_index": index,
                "total_chunks": total,
            }
            if span.start is not None:
                chunk_metadata["chunk_position"] = span.start
            if span.end is not None:
                chunk_metadata["chunk_end_position"] = span.end
            documents.append(
                EnhancedDocument(
                    id=f"{source_file}_{index}",
                    content=span.content,
                    metadata=chunk_metadata,
                    token_count=count_text_tokens(span.content) if self._use_token_counting else None,
                    character_count=len(span.content),
                    chunk_index=index,
                    total_chunks=total,
                )
            )
        return documents


class RecursiveChunker(BaseChunker):
    """Enhanced recursive character text splitter."""

    strategy_name = "recursive"

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        separators = ["\n\n", "\n", ". ", " ", ""]
        if metadata and metadata.get("source_type") == "code":
            separators = ["\n\nclass ", "\n\ndef ", "\n\n", "\n", " ", ""]
        elif metadata and metadata.get("source_type") == "markdown":
            separators = ["\n## ", "\n### ", "\n\n", "\n", " ", ""]

        # Positions must come from the verbatim splitter output — the context
        # prefix and merge joins below rewrite chunk text and would break
        # position lookup (and with it page attribution).
        raw_chunks = self._recursive_splitter(separators).split_text(text)
        positioned = self._merge_small_chunks(
            list(zip(_locate_chunks(text, raw_chunks, _verbatim_prefix), raw_chunks, strict=True))
        )
        chunks = self._add_document_context([chunk for _, chunk in positioned], metadata)
        return self._build_documents(
            [_ChunkSpan(chunk, start) for (start, _), chunk in zip(positioned, chunks, strict=True)], metadata
        )


class CharacterChunker(BaseChunker):
    """Fixed-size windows cut at exact source positions.

    Window size and overlap are measured in the configured length unit
    (tokens, characters, or words), so ``chunk_size`` means the same thing
    here as for every other strategy; windows are sliced verbatim from the
    source text.
    """

    strategy_name = "character"

    def _unit_starts(self, text: str) -> list[int]:
        """Character offset where each length unit of ``text`` starts."""
        if self.config.length_function == LengthFunction.TOKEN:
            _, offsets = fixed_tokenizer().decode_with_offsets(fixed_tokenizer().encode(text, disallowed_special=()))
            return offsets
        if self.config.length_function == LengthFunction.WORD:
            return [match.start() for match in re.finditer(r"\S+", text)]
        return list(range(len(text)))

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not text:
            return []

        chunk_size = self.config.chunk_size
        overlap = min(self._calculate_overlap(chunk_size), chunk_size - 1)
        step = chunk_size - overlap
        unit_starts = self._unit_starts(text)
        spans: list[_ChunkSpan] = []

        first_unit = 0
        while first_unit < len(unit_starts):
            last_unit = first_unit + chunk_size
            start = unit_starts[first_unit]
            end = unit_starts[last_unit] if last_unit < len(unit_starts) else len(text)
            chunk = text[start:end]
            if chunk.strip():
                spans.append(_ChunkSpan(chunk, start, end))
            if last_unit >= len(unit_starts):
                break
            first_unit += step

        return self._build_documents(spans, metadata)


class TokenAwareChunker(BaseChunker):
    """Fixed-size token chunking optimized for LLMs."""

    strategy_name = "token_aware"

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not self._use_token_counting:
            raise RuntimeError(
                "TokenAwareChunker requires TOKEN length function but tokenizer is not available. "
                "The chunking configuration must use token length accounting."
            )

        from chonkie import (  # noqa: PLC0415  # LAYER-1: chonkie is a heavy dependency, loaded on first use
            TokenChunker as ChonkieTokenChunker,
        )

        if not text or text.isspace():
            return []

        # ``max_tokens_per_chunk`` is a hard quality limit in the existing
        # config, so the effective Chonkie window cannot exceed it.
        chunk_size = min(self.config.chunk_size, self.config.max_tokens_per_chunk)
        overlap = min(self._calculate_overlap(chunk_size), chunk_size - 1)
        chonkie_chunks = ChonkieTokenChunker(
            tokenizer=cast(Any, fixed_tokenizer()),
            chunk_size=chunk_size,
            chunk_overlap=overlap,
        ).chunk(text)
        chunks = self._add_document_context([chunk.text for chunk in chonkie_chunks], metadata)
        return self._build_documents(
            [
                _ChunkSpan(chunk, chonkie_chunk.start_index, chonkie_chunk.end_index)
                for chonkie_chunk, chunk in zip(chonkie_chunks, chunks, strict=True)
            ],
            metadata,
        )


class JsonChunker(BaseChunker):
    """Chunker for JSON documents: splits objects and arrays by structure up to ``chunk_size``.

    Arrays are split item by item wherever they appear, so a document holding one large list still
    produces many chunks. No chunk exceeds ``config.max_tokens_per_chunk``: a value the structural
    splitter cannot break (for example one very long string) is split as text, because embedding
    providers reject oversized inputs and one rejected chunk fails the whole document.

    JSON chunks are re-serialized objects, not source slices, so they carry no
    source position and do not overlap structurally.
    """

    strategy_name = "json"

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        source_file = (metadata or {}).get("source_file", "document")
        # A UTF-8 BOM is an encoding marker, not document content.
        text = text.removeprefix("\ufeff")
        try:
            json_data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ChunkingError(
                f"'{source_file}' is not valid JSON, so the JSON chunking strategy cannot split it: {exc}",
                chunking_strategy="json",
            ) from exc
        if not isinstance(json_data, (dict, list)):
            raise ChunkingError(
                f"'{source_file}' is a bare JSON value; the JSON chunking strategy needs an object or array"
            )

        length_function = self._get_length_function()

        class _SizedJsonSplitter(RecursiveJsonSplitter):
            @staticmethod
            def _json_size(data: dict[str, Any]) -> int:
                return length_function(json.dumps(data, ensure_ascii=False))

        try:
            # LangChain annotates json_data as a dict, but convert_lists=True also accepts a top-level array.
            pieces = _SizedJsonSplitter(max_chunk_size=self.config.chunk_size).split_text(
                json_data=cast(dict[str, Any], json_data), convert_lists=True, ensure_ascii=False
            )
        except RecursionError:
            # Nesting too deep for the splitter's recursion; keep the document and split it as text instead.
            pieces = [text]
        chunks = self._split_oversized_pieces(pieces)
        return self._build_documents([_ChunkSpan(chunk, None) for chunk in chunks], metadata)

    def _split_oversized_pieces(self, pieces: list[str]) -> list[str]:
        """Split any piece over ``max_tokens_per_chunk`` tokens as text; the JSON splitter cannot break a scalar."""
        token_limit = self.config.max_tokens_per_chunk
        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=token_limit,
            chunk_overlap=self._calculate_overlap(token_limit),
            length_function=count_text_tokens,
        )
        chunks: list[str] = []
        for piece in pieces:
            if count_text_tokens(piece) <= token_limit:
                chunks.append(piece)
            else:
                chunks.extend(text_splitter.split_text(piece))
        return chunks


class _StructureAwareChunker(BaseChunker):
    """Base for chunkers that split on headers, then split any section larger than ``chunk_size``."""

    def _build_docs_from_header_chunks(
        self,
        text: str,
        sections: list,
        metadata: dict[str, Any] | None,
    ) -> list[EnhancedDocument]:
        length_fn = self._get_length_function()
        splitter = self._recursive_splitter(["\n\n", "\n", ". ", " ", ""])
        pieces: list[tuple[str, dict[str, Any]]] = []

        for section in sections:
            section_metadata = dict(section.metadata)
            for header in ("Header 1", "Header 2", "Header 3"):
                if header in section.metadata:
                    section_metadata["section_title"] = section.metadata[header]
                    break
            section_text = section.page_content
            sub_texts = (
                splitter.split_text(section_text)
                if length_fn(section_text) > self.config.chunk_size
                else [section_text]
            )
            pieces.extend((sub_text, section_metadata) for sub_text in sub_texts if sub_text.strip())

        positions = _locate_chunks(text, [piece for piece, _ in pieces], _first_line)
        return self._build_documents(
            [
                _ChunkSpan(piece, position, metadata=section_metadata)
                for (piece, section_metadata), position in zip(pieces, positions, strict=True)
            ],
            metadata,
        )


class MarkdownChunker(_StructureAwareChunker):
    """Chunker for Markdown documents. Splits on headers, then applies size control."""

    strategy_name = "markdown"

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        splitter = MarkdownHeaderTextSplitter(
            headers_to_split_on=[("#", "Header 1"), ("##", "Header 2"), ("###", "Header 3")]
        )
        return self._build_docs_from_header_chunks(text, splitter.split_text(text), metadata)


class HtmlChunker(_StructureAwareChunker):
    """Chunker for HTML documents. Splits on headers, then applies size control."""

    strategy_name = "html"

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        splitter = HTMLHeaderTextSplitter(
            headers_to_split_on=[("h1", "Header 1"), ("h2", "Header 2"), ("h3", "Header 3")]
        )
        return self._build_docs_from_header_chunks(text, splitter.split_text(text), metadata)


_CODE_LANGUAGES_BY_EXTENSION: dict[str, Language] = {
    ".py": Language.PYTHON,
    ".js": Language.JS,
    ".jsx": Language.JS,
    ".ts": Language.TS,
    ".tsx": Language.TS,
    ".java": Language.JAVA,
    ".cpp": Language.CPP,
    ".hpp": Language.CPP,
    ".c": Language.C,
    ".h": Language.C,
    ".cs": Language.CSHARP,
    ".php": Language.PHP,
    ".rb": Language.RUBY,
    ".go": Language.GO,
    ".rs": Language.RUST,
    ".swift": Language.SWIFT,
    ".kt": Language.KOTLIN,
    ".scala": Language.SCALA,
    ".r": Language.R,
}


class CodeChunker(BaseChunker):
    """Chunker for source code: splits on the file language's class and function boundaries.

    The language comes from the file extension. Text with no recognized
    language (other extensions, or non-code files in a KB set to the code
    strategy) splits on blank lines, lines, and spaces.
    """

    strategy_name = "code"

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        language = _CODE_LANGUAGES_BY_EXTENSION.get((metadata or {}).get("file_extension", ""))
        separators = (
            RecursiveCharacterTextSplitter.get_separators_for_language(language)
            if language is not None
            else ["\n\n", "\n", " ", ""]
        )
        chunks = self._recursive_splitter(separators).split_text(text)
        positions = _locate_chunks(text, chunks, _verbatim_prefix)
        span_metadata = {"code_language": language.value if language is not None else None}
        return self._build_documents(
            [
                _ChunkSpan(chunk, position, metadata=span_metadata)
                for chunk, position in zip(chunks, positions, strict=True)
            ],
            metadata,
        )


# Boundary-detection knobs, pinned at chonkie's defaults. They are part of
# ``semantic_chunking_fingerprint()``, so changing any of them consciously
# rebuilds semantic KB indexes.
_SEMANTIC_CHONKIE_PARAMS: dict[str, Any] = {
    "threshold": 0.8,
    "similarity_window": 3,
    "min_sentences_per_chunk": 1,
    "min_characters_per_sentence": 24,
    "skip_window": 0,
}


class SemanticChunkingUnavailableError(RuntimeError):
    """Semantic chunking was requested but its local boundary model cannot be provided."""


def semantic_chunking_fingerprint() -> dict[str, Any]:
    """Pinned identity of the semantic boundary detector.

    Everything here changes the chunks semantic chunking produces, so all of it
    enters ``build_kb_cache_fingerprint`` for semantic KBs: a chonkie upgrade,
    a boundary-model change, or a knob change rebuilds affected indexes
    consciously instead of serving chunks a different detector produced.
    """
    return {
        "chonkie": importlib_metadata.version("chonkie"),
        "model": SEMANTIC_BOUNDARY_MODEL,
        "revision": SEMANTIC_BOUNDARY_MODEL_REVISION,
        **_SEMANTIC_CHONKIE_PARAMS,
    }


def chonkie_token_chunking_fingerprint() -> dict[str, str]:
    """Return the pinned engine identity for generic token chunking."""
    return {"chonkie": importlib_metadata.version("chonkie")}


_semantic_embeddings_lock = threading.Lock()
_semantic_embeddings: Any | None = None


def semantic_boundary_embeddings() -> Any:
    """Load the boundary-detection embedding handler once per process.

    The potion model is a static model2vec model (CPU-only, no torch,
    deterministic) used ONLY to place chunk boundaries; storage and search
    embeddings remain the KB's LiteLLM embedder. The snapshot is
    revision-pinned and must be prefetched into the image cache (see
    scripts/prefetch_semantic_model.py); runtime indexing never downloads it.

    Raises SemanticChunkingUnavailableError when the model cannot be loaded —
    semantic chunking never silently degrades to another strategy.
    """
    global _semantic_embeddings
    with _semantic_embeddings_lock:
        if _semantic_embeddings is None:
            try:
                from chonkie.embeddings.model2vec import (  # noqa: PLC0415  # LAYER-1: chonkie is a heavy dependency, loaded on first use
                    Model2VecEmbeddings,
                )
                from huggingface_hub import (  # noqa: PLC0415  # LAYER-1: huggingface_hub is a heavy dependency, loaded on first use
                    snapshot_download,
                )
                from model2vec import (  # noqa: PLC0415  # LAYER-1: model2vec is a heavy dependency, loaded on first use
                    StaticModel,
                )

                class _Cl100kBudgetEmbeddings(Model2VecEmbeddings):
                    """Boundary model whose chunker budgets in cl100k tokens.

                    chonkie takes its size tokenizer from the embedding
                    handler; returning the tiktoken encoding keeps semantic
                    ``chunk_size`` in the same units as every other chunker.
                    """

                    def get_tokenizer(self):  # noqa: D102 — contract documented on the class
                        return fixed_tokenizer()

                path = snapshot_download(
                    SEMANTIC_BOUNDARY_MODEL,
                    revision=SEMANTIC_BOUNDARY_MODEL_REVISION,
                    ignore_patterns=list(SEMANTIC_BOUNDARY_MODEL_IGNORE_PATTERNS),
                    local_files_only=True,
                )
                _semantic_embeddings = _Cl100kBudgetEmbeddings(model=StaticModel.from_pretrained(path))
            except Exception as e:
                raise SemanticChunkingUnavailableError(
                    "Semantic chunking requires the local boundary model "
                    f"'{SEMANTIC_BOUNDARY_MODEL}' (revision {SEMANTIC_BOUNDARY_MODEL_REVISION}), "
                    f"which could not be loaded: {e}"
                ) from e
        return _semantic_embeddings


class SemanticChunker(BaseChunker):
    """Semantic boundary chunking backed by chonkie's local-model detector.

    Boundaries land where the boundary model detects topic shifts (Savitzky-
    Golay-filtered similarity minima over sentence windows). Groups exceeding
    ``chunk_size`` (cl100k tokens) are split on sentence boundaries within the
    group by chonkie.

    Deliberate contract: semantic chunks do NOT apply sliding overlap.
    Boundaries are meaning-chosen, and duplicating text across a semantic
    boundary would defeat the point — ``config.overlap`` is ignored here.
    """

    strategy_name = "semantic"

    def __init__(self, config: ChunkingConfig | None = None, **kwargs):
        super().__init__(config, **kwargs)
        # Built lazily so construction stays cheap on the event loop; the
        # model loads inside chunk_text, which runs in a worker thread.
        self._chonkie: Any | None = None

    def _chonkie_chunker(self) -> Any:
        if self._chonkie is None:
            try:
                from chonkie.chunker.semantic import (  # noqa: PLC0415  # LAYER-1: chonkie is a heavy dependency, loaded on first use
                    SemanticChunker as ChonkieSemanticChunker,
                )

                self._chonkie = ChonkieSemanticChunker(
                    embedding_model=semantic_boundary_embeddings(),
                    chunk_size=self.config.chunk_size,
                    **_SEMANTIC_CHONKIE_PARAMS,
                )
            except SemanticChunkingUnavailableError:
                raise
            except Exception as e:
                raise SemanticChunkingUnavailableError(f"Failed to construct the semantic chunker: {e}") from e
        return self._chonkie

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not text or text.isspace():
            return []

        chonkie_chunks = list(self._chonkie_chunker().chunk(text))
        chunks = self._add_document_context([chunk.text for chunk in chonkie_chunks], metadata)
        return self._build_documents(
            [
                _ChunkSpan(chunk, chonkie_chunk.start_index, chonkie_chunk.end_index)
                for chonkie_chunk, chunk in zip(chonkie_chunks, chunks, strict=True)
            ],
            metadata,
        )


class DocumentSplitter:
    """Factory for creating chunkers based on strategy."""

    CHUNKERS = {
        ChunkingStrategy.RECURSIVE: RecursiveChunker,
        ChunkingStrategy.CHARACTER: CharacterChunker,
        ChunkingStrategy.TOKEN: TokenAwareChunker,
        ChunkingStrategy.MARKDOWN: MarkdownChunker,
        ChunkingStrategy.HTML: HtmlChunker,
        ChunkingStrategy.CODE: CodeChunker,
        ChunkingStrategy.JSON: JsonChunker,
        ChunkingStrategy.SEMANTIC: SemanticChunker,
    }

    @staticmethod
    def create_chunker(config: ChunkingConfig) -> BaseChunker:
        """Create appropriate chunker based on configuration."""
        return DocumentSplitter.CHUNKERS[config.strategy](config)


_cached_configs: dict[str, ChunkingConfig] | None = None


def _load_chunking_configs() -> dict[str, ChunkingConfig]:
    """Load chunking configurations from YAML file."""
    global _cached_configs

    if _cached_configs is not None:
        return _cached_configs

    config_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    config_path = os.path.join(config_dir, "config", "chunking_defaults.yaml")

    try:
        with open(config_path, encoding="utf-8") as f:
            yaml_config = yaml.safe_load(f)

        configs = {}
        global_defaults = yaml_config.get("global_defaults", {})

        for doc_type, type_config in yaml_config.get("document_types", {}).items():
            merged_config = {**global_defaults, **type_config}

            if "strategy" in merged_config:
                merged_config["strategy"] = ChunkingStrategy(merged_config["strategy"])

            if "length_function" in merged_config:
                merged_config["length_function"] = LengthFunction(merged_config["length_function"])

            configs[doc_type] = ChunkingConfig(**merged_config)

        _cached_configs = configs
        return configs

    except Exception as e:
        logger.error(f"Failed to load chunking config from {config_path}: {e}")
        raise RuntimeError(f"Failed to load chunking configuration: {e}") from e


def get_document_type_config(document_type: str) -> ChunkingConfig:
    """Get the YAML chunking configuration for a document type.

    Every document type and KB source type that reaches chunking has an entry;
    a missing one is a configuration error, not a reason to borrow another
    type's settings. Returns a copy so callers can never mutate the cached
    YAML defaults.
    """
    configs = _load_chunking_configs()
    if document_type not in configs:
        raise ValueError(f"No chunking configuration for document type '{document_type}'")
    return configs[document_type].model_copy()


@dataclass(frozen=True)
class ChunkingOverrides:
    """KB-level chunking knobs applied on top of per-document-type YAML defaults.

    ``overlap`` is a KB setting every KB stores, so it is always the KB's value
    (a fraction of the resolved chunk size, like ``ChunkingConfig.overlap``);
    the YAML sets no per-type overlap. ``chunk_size`` and ``strategy`` override
    only when explicitly set (``None`` means "use the document type's YAML
    value").
    """

    chunk_size: int | None
    overlap: float
    strategy: ChunkingStrategy | None = None


def resolve_chunking_config(document_type: str, overrides: ChunkingOverrides) -> ChunkingConfig:
    """Resolve a document type's YAML chunking defaults with KB-level overrides applied."""
    update: dict[str, Any] = {"overlap": overrides.overlap}
    if overrides.chunk_size is not None:
        update["chunk_size"] = overrides.chunk_size
    if overrides.strategy is not None:
        update["strategy"] = overrides.strategy
    return get_document_type_config(document_type).model_copy(update=update)

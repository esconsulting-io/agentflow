# pyright: reportOptionalMemberAccess=false
from abc import ABC
import asyncio
from enum import Enum
import json
import logging
import os
from typing import Any

from langchain_text_splitters import (
    HTMLHeaderTextSplitter,
    MarkdownHeaderTextSplitter,
    PythonCodeTextSplitter,
    RecursiveCharacterTextSplitter,
    RecursiveJsonSplitter,
)
from pydantic import BaseModel, Field

# tiktoken for token counting (cl100k_base — used by all OpenAI models)
import tiktoken
import yaml

from framework.knowledge.base.document import Document
from framework.knowledge.constants import DEFAULT_CHUNK_SIZE, MAX_CONFIGURABLE_CHUNK_SIZE, MIN_CONFIGURABLE_CHUNK_SIZE
from framework.knowledge.metadata_extractor import DocumentMetadata, metadata_extractor

_TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")

# Optional imports - gracefully handle missing dependencies
try:
    from langchain_experimental.text_splitter import SemanticChunker as LC_SemanticChunker

    SEMANTIC_CHUNKING_AVAILABLE = True
except ImportError:
    SEMANTIC_CHUNKING_AVAILABLE = False

logger = logging.getLogger(__name__)


def _count_tokens(text: str) -> int:
    """Count tokens using tiktoken cl100k_base encoding."""
    if not text:
        return 0
    return len(_TIKTOKEN_ENC.encode(text))


def extract_chunk_provenance(
    text: str,
    chunk_start: int,
    chunk_end: int,
    document_metadata: DocumentMetadata | None = None,
) -> dict[str, Any]:
    """
    Extract basic positional information for a chunk within a document.

    Args:
        text: Full document text
        chunk_start: Character position where chunk starts
        chunk_end: Character position where chunk ends
        document_metadata: Document metadata containing page information

    Returns:
        Dictionary with basic positional information
    """
    provenance = {
        "chunk_position": chunk_start,
        "chunk_end_position": chunk_end,
        "chunk_length": chunk_end - chunk_start,
        "page_number": None,
    }

    # Extract page information if available. Requires non-empty text to map
    # character positions onto pages — an empty document has no characters to
    # distribute across pages, so leave page_number unset instead of dividing by zero.
    if document_metadata and hasattr(document_metadata, "page_count") and document_metadata.page_count and len(text):
        # Estimate page number based on position (rough approximation)
        chars_per_page = len(text) / document_metadata.page_count
        estimated_page = int(chunk_start / chars_per_page) + 1
        provenance["page_number"] = min(estimated_page, document_metadata.page_count)

    return provenance


class ChunkingStrategy(str, Enum):
    """Available chunking strategies."""

    RECURSIVE = "recursive"
    CHARACTER = "character"
    SEMANTIC = "semantic"
    MARKDOWN = "markdown"
    HTML = "html"
    CODE = "code"
    JSON = "json"
    TOKEN = "token"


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
        "description": "Fixed-size character windows with overlap. Useful for uniform logs, CSV, and plain text.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.SEMANTIC.value,
        "label": "Semantic",
        "description": (
            "Embeddings-based semantic boundary detection when an embedder is supplied; otherwise recursive fallback."
        ),
        "available": SEMANTIC_CHUNKING_AVAILABLE,
        "requires_embedder": True,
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
        "description": "Python-aware code splitting today. Other languages use the same conservative splitter.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.JSON.value,
        "label": "JSON-aware",
        "description": "Parses JSON and splits by object structure; invalid JSON falls back to recursive splitting.",
        "available": True,
    },
    {
        "value": ChunkingStrategy.TOKEN.value,
        "label": "Token-aware",
        "description": "Uses token counts for LLM context limits while preserving text boundaries.",
        "available": True,
    },
)


def get_supported_chunking_strategies() -> list[dict[str, Any]]:
    """Return UI/API metadata for every selectable chunking strategy."""
    return [dict(item) for item in _SUPPORTED_CHUNKING_STRATEGIES]


def parse_chunking_strategy(name: str | None) -> ChunkingStrategy | None:
    """Parse a user-supplied chunking strategy, raising ValueError for invalid names.

    Returns ``None`` for any of: ``None``, an empty/whitespace string, or the
    literal sentinel ``"auto"``. All three mean "let the KB pick the default
    based on document type" — they are intentionally collapsed.
    """
    if name is None:
        return None
    normalized = str(name).strip().lower()
    if not normalized or normalized == "auto":
        return None
    try:
        return ChunkingStrategy(normalized)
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

    # Strategy selection
    strategy: ChunkingStrategy = ChunkingStrategy.RECURSIVE
    length_function: LengthFunction = LengthFunction.TOKEN

    # Size configuration
    chunk_size: int = Field(default=DEFAULT_CHUNK_SIZE, ge=MIN_CONFIGURABLE_CHUNK_SIZE, le=MAX_CONFIGURABLE_CHUNK_SIZE)
    min_chunk_size: int = Field(default=100, ge=50)
    max_chunk_size: int = Field(default=2000, ge=500)

    # Overlap configuration (simplified)
    overlap: float = Field(default=0.15, ge=0.0)
    # Auto-detect mode: if < 1.0 = percentage (0.15 = 15%), if >= 1.0 = absolute (180 = 180 chars)

    # Token configuration (LiteLLM handles tokenization automatically)
    preserve_sentence_boundaries: bool = True
    preserve_paragraph_boundaries: bool = True

    # Quality controls
    min_tokens_per_chunk: int = Field(default=50, ge=1)
    max_tokens_per_chunk: int = Field(default=1500, ge=10)
    discard_short_chunks: bool = True
    merge_small_chunks: bool = True

    # Semantic chunking specific (only used when strategy=SEMANTIC)
    semantic_similarity_threshold: float = Field(default=0.76, ge=0.0, le=1.0)
    semantic_buffer_size: int = Field(default=1, ge=1, le=5)

    # Document structure preservation
    preserve_headers: bool = True
    preserve_code_blocks: bool = True
    add_document_context: bool = True

    # Metadata enrichment
    include_chunk_position: bool = True


class EnhancedDocument(Document):
    """Document with enhanced chunking metadata."""

    id: str  # Add id field  # type: ignore[reportGeneralTypeIssues]
    token_count: int | None = None
    character_count: int | None = None
    chunk_index: int = Field(0, description="Index if this is a chunk of a larger document")
    total_chunks: int = 0
    document_context: str | None = None
    document_metadata: DocumentMetadata | None = None


class BaseChunker(ABC):  # noqa: B024
    """Base class for all chunking strategies."""

    def __init__(self, config: ChunkingConfig | None = None, **kwargs):
        self.config = config if config is not None else ChunkingConfig(**kwargs)
        self._use_token_counting = self.config.length_function == LengthFunction.TOKEN

    def _count_tokens(self, text: str) -> int:
        """Count tokens using tiktoken cl100k_base."""
        return _count_tokens(text)

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        """Chunk text into documents with enhanced metadata.
        Subclasses should override; default raises NotImplementedError but keeps class concrete for testing.
        """
        raise NotImplementedError("chunk_text must be implemented by subclasses")

    def _create_chunk_document(
        self,
        parent_doc: Document,
        content: str,
        chunk_index: int,
        chunk_type: str | None = None,
    ) -> Document:
        """Create a chunk Document compatible with existing tests."""
        ct = chunk_type or getattr(self.config, "strategy", ChunkingStrategy.RECURSIVE).value
        return Document(
            id=f"{parent_doc.id}_{chunk_index}",
            content=content,
            metadata={},
            chunk_index=chunk_index,
            parent_doc_id=parent_doc.id,
            chunk_type=ct,
        )

    @property
    def strategy(self) -> ChunkingStrategy:
        return getattr(self.config, "strategy", ChunkingStrategy.RECURSIVE)

    def validate_chunks(self, chunks: list[Document]) -> list[str]:
        """Basic validation: flag empty and oversized chunks."""
        warnings: list[str] = []
        if any((not getattr(c, "content", "") or not str(c.content).strip()) for c in chunks):
            warnings.append("Empty chunks detected")
        max_size = getattr(self.config, "chunk_size", 1000)
        if any(len(getattr(c, "content", "") or "") > max_size for c in chunks):
            warnings.append("Oversized chunks detected")
        return warnings

    async def chunk_text_with_metadata(
        self,
        text: str,
        file_path: str = None,
        metadata: dict[str, Any] | None = None,
        enable_llm_enrichment: bool = False,
    ) -> list[EnhancedDocument]:
        """Chunk text with enhanced document metadata extraction."""
        document_metadata = None
        if file_path:
            document_metadata = await metadata_extractor.extract_metadata(
                file_path, text, use_llm=enable_llm_enrichment
            )

        chunks = await asyncio.to_thread(self.chunk_text, text, metadata)

        for chunk in chunks:
            chunk.document_metadata = document_metadata

            if document_metadata:
                enhanced_metadata = {
                    **chunk.metadata,
                    "document_title": document_metadata.title,
                    "document_author": document_metadata.author,
                    "document_type": document_metadata.file_type,
                    "file_size": document_metadata.file_size,
                    "created_date": (
                        document_metadata.created_date.isoformat() if document_metadata.created_date else None
                    ),
                    "modified_date": (
                        document_metadata.modified_date.isoformat() if document_metadata.modified_date else None
                    ),
                    "word_count": document_metadata.word_count,
                    "language": document_metadata.language,
                    "headers": document_metadata.headers,
                    "keywords": document_metadata.keywords,
                    "llm_summary": (document_metadata.summary if hasattr(document_metadata, "summary") else None),
                }
                chunk.metadata = enhanced_metadata

        for i, chunk in enumerate(chunks):
            chunk_provenance = {
                "prev_chunk_id": chunks[i - 1].id if i > 0 else None,
                "next_chunk_id": chunks[i + 1].id if i < len(chunks) - 1 else None,
            }

            chunk_start = chunk.metadata.get("chunk_position", 0)
            chunk_end = chunk_start + len(chunk.content)

            provenance = extract_chunk_provenance(text, chunk_start, chunk_end, document_metadata)
            chunk_provenance.update(provenance)

            chunk.metadata.update(chunk_provenance)

        return chunks

    def _get_length_function(self):
        """Get the appropriate length function based on configuration."""
        if self._use_token_counting:
            return self._count_tokens
        elif self.config.length_function == LengthFunction.WORD:
            return lambda x: len(x.split())
        else:
            return len

    def _calculate_overlap(self, chunk_size: int) -> int:
        """
        Calculate overlap - auto-detects percentage vs absolute.

        If overlap < 1.0: Treat as percentage (0.15 = 15% of chunk_size)
        If overlap >= 1.0: Treat as absolute character/token count
        """
        if self.config.overlap < 1.0:
            # Percentage mode (0.15 = 15%)
            return int(chunk_size * self.config.overlap)
        else:
            # Absolute mode (180 = 180 chars)
            return int(self.config.overlap)

    def _validate_chunk_quality(self, chunk: str) -> bool:
        """Validate if chunk meets quality requirements."""
        if self._use_token_counting:
            token_count = self._count_tokens(chunk)
            if token_count < self.config.min_tokens_per_chunk:
                return False
            if token_count > self.config.max_tokens_per_chunk:
                return False

        return not len(chunk.strip()) < self.config.min_chunk_size

    def _add_document_context(self, chunks: list[str], metadata: dict[str, Any] | None = None) -> list[str]:
        """Add document context to chunks if enabled."""
        if not self.config.add_document_context or not metadata:
            return chunks

        context_parts = []
        if metadata and metadata.get("title"):
            context_parts.append(f"Document: {metadata['title']}")
        if metadata and metadata.get("section"):
            context_parts.append(f"Section: {metadata['section']}")

        if context_parts:
            context = " | ".join(context_parts)
            return [f"[{context}]\n\n{chunk}" for chunk in chunks]

        return chunks

    def _merge_small_chunks(self, chunks: list[str]) -> list[str]:
        """Merge adjacent small chunks to meet minimum token requirements."""
        if not self.config.merge_small_chunks or not self._use_token_counting:
            return chunks

        merged_chunks = []
        current_chunk = ""
        current_tokens = 0

        for chunk in chunks:
            chunk_tokens = self._count_tokens(chunk)

            if not current_chunk:
                current_chunk = chunk
                current_tokens = chunk_tokens
                continue

            if current_tokens + chunk_tokens > self.config.max_tokens_per_chunk:
                merged_chunks.append(current_chunk)
                current_chunk = chunk
                current_tokens = chunk_tokens
                continue

            if current_tokens < self.config.min_tokens_per_chunk:
                current_chunk = current_chunk + "\n\n" + chunk
                current_tokens = self._count_tokens(current_chunk)
            else:
                merged_chunks.append(current_chunk)
                current_chunk = chunk
                current_tokens = chunk_tokens

        if current_chunk:
            merged_chunks.append(current_chunk)

        return merged_chunks


class RecursiveChunker(BaseChunker):
    """Enhanced recursive character text splitter."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        length_function = self._get_length_function()
        overlap = self._calculate_overlap(self.config.chunk_size)

        # Custom separators based on document type
        separators = ["\n\n", "\n", ". ", " ", ""]
        if metadata and metadata.get("source_type") == "code":
            separators = ["\n\nclass ", "\n\ndef ", "\n\n", "\n", " ", ""]
        elif metadata and metadata.get("source_type") == "markdown":
            separators = ["\n## ", "\n### ", "\n\n", "\n", " ", ""]

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.config.chunk_size,
            chunk_overlap=overlap,
            length_function=length_function,
            separators=separators,
            keep_separator=True,
        )

        chunks = splitter.split_text(text)
        chunks = self._add_document_context(chunks, metadata)
        chunks = self._merge_small_chunks(chunks)

        enhanced_docs = []
        search_from = 0

        for i, chunk in enumerate(chunks):
            if not self._validate_chunk_quality(chunk) and self.config.discard_short_chunks:
                continue

            # Track position by scanning forward — avoids O(n) full-text search
            chunk_start = text.find(chunk[:80], search_from) if len(chunk) >= 80 else text.find(chunk, search_from)
            if chunk_start == -1:
                chunk_start = search_from
            search_from = chunk_start + len(chunk)

            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk,
                    metadata={
                        **(metadata or {}),
                        "chunk_strategy": "recursive",
                        "chunk_index": i,
                        "total_chunks": len(chunks),
                        "chunk_position": chunk_start,
                    },
                    token_count=self._count_tokens(chunk) if self._use_token_counting else None,
                    character_count=len(chunk),
                    chunk_index=i,
                    total_chunks=len(chunks),
                )
            )

        return enhanced_docs


class CharacterChunker(BaseChunker):
    """Fixed-size character chunker with deterministic overlap."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not text:
            return []

        chunk_size = max(1, int(self.config.chunk_size))
        overlap = min(max(0, self._calculate_overlap(chunk_size)), chunk_size - 1)
        step = max(1, chunk_size - overlap)
        source_file = (metadata or {}).get("source_file", "unknown")
        chunks: list[tuple[int, str]] = []

        start = 0
        while start < len(text):
            chunk = text[start : start + chunk_size]
            if chunk.strip():
                chunks.append((start, chunk))
            if start + chunk_size >= len(text):
                break
            start += step

        return [
            EnhancedDocument(
                id=f"{source_file}_{i}",
                content=chunk,
                metadata={
                    **(metadata or {}),
                    "chunk_strategy": "character",
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                    "chunk_position": start_position,
                },
                token_count=self._count_tokens(chunk) if self._use_token_counting else None,
                character_count=len(chunk),
                chunk_index=i,
                total_chunks=len(chunks),
            )
            for i, (start_position, chunk) in enumerate(chunks)
        ]


class SemanticChunker(BaseChunker):
    """Semantic chunking using embeddings.

    Requires a real LangChain-compatible embedder to produce
    meaningful semantic boundaries. Falls back to RecursiveChunker when
    no embedder or library is available — hash-based fakes produce random
    boundaries and are worse than deterministic splitting.
    """

    def __init__(self, config: ChunkingConfig, embedder: Any | None = None):
        super().__init__(config)
        self.semantic_splitter = None

        if not SEMANTIC_CHUNKING_AVAILABLE:
            logger.warning("langchain_experimental not installed, SemanticChunker will use recursive fallback.")
            return

        if embedder is None:
            logger.warning("No embedder provided for SemanticChunker, using recursive fallback.")
            return

        try:
            self.semantic_splitter = LC_SemanticChunker(embeddings=embedder)
        except Exception as e:  # noqa: BLE001 — SemanticChunker init depends on LangChain internals
            logger.error(f"Failed to initialize SemanticChunker: {e}")
            self.semantic_splitter = None

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not self.semantic_splitter:
            return RecursiveChunker(self.config).chunk_text(text, metadata)

        chunks = self.semantic_splitter.split_text(text)
        chunks = self._add_document_context(chunks, metadata)

        enhanced_docs = []
        for i, chunk in enumerate(chunks):
            if not self._validate_chunk_quality(chunk) and self.config.discard_short_chunks:
                continue

            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk,
                    metadata={
                        **(metadata or {}),
                        "chunk_strategy": "semantic",
                        "chunk_index": i,
                        "total_chunks": len(chunks),
                    },
                    token_count=self._count_tokens(chunk) if self._use_token_counting else None,
                    character_count=len(chunk),
                    chunk_index=i,
                    total_chunks=len(chunks),
                )
            )

        return enhanced_docs


class TokenAwareChunker(BaseChunker):
    """Token-aware chunking optimized for LLMs."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not self._use_token_counting:
            raise RuntimeError(
                "TokenAwareChunker requires TOKEN length function but tokenizer is not available. "
                "LiteLLM must be installed for token-based chunking."
            )

        # Use character-based splitting initially, then apply token limits
        overlap = self._calculate_overlap(self.config.chunk_size)

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.config.chunk_size,
            chunk_overlap=overlap,
            length_function=len,  # Use character length for initial splitting
            separators=["\n\n", "\n", ". ", " ", ""],
            keep_separator=True,
        )

        chunks = splitter.split_text(text)
        chunks = self._add_document_context(chunks, metadata)
        chunks = self._merge_small_chunks(chunks)

        return self._process_chunks_iteratively(chunks, metadata)

    def _process_chunks_iteratively(self, chunks: list[str], metadata: dict[str, Any] | None) -> list[EnhancedDocument]:
        """Process chunks iteratively to handle oversized chunks without recursion."""
        # Constants for readability
        MAX_SPLIT_DEPTH = 5
        MIN_SPLIT_SIZE = 100

        enhanced_docs = []
        chunks_to_process = [(chunk, i, 0) for i, chunk in enumerate(chunks)]

        while chunks_to_process:
            chunk, original_index, split_depth = chunks_to_process.pop(0)
            token_count = self._count_tokens(chunk)

            # Skip chunks that don't meet minimum requirements
            if self._should_skip_chunk(token_count):
                continue

            # Handle oversized chunks
            if token_count > self.config.max_tokens_per_chunk:
                sub_chunks = self._split_oversized_chunk(chunk, split_depth, MAX_SPLIT_DEPTH, MIN_SPLIT_SIZE)
                if sub_chunks:
                    # Add sub-chunks back to processing queue
                    for sub_chunk in sub_chunks:
                        chunks_to_process.append((sub_chunk, original_index, split_depth + 1))
                    continue

            # Create final enhanced document
            enhanced_doc = self._create_enhanced_document(
                chunk,
                token_count,
                original_index,
                split_depth,
                metadata,
                len(enhanced_docs),
                len(chunks),
            )
            enhanced_docs.append(enhanced_doc)

        return enhanced_docs

    def _should_skip_chunk(self, token_count: int) -> bool:
        """Check if chunk should be skipped based on minimum requirements."""
        return token_count < self.config.min_tokens_per_chunk and self.config.discard_short_chunks

    def _split_oversized_chunk(self, chunk: str, split_depth: int, max_depth: int, min_size: int) -> list[str] | None:
        """Attempt to split an oversized chunk into smaller pieces."""
        # Prevent infinite loops
        if split_depth >= max_depth:
            logger.warning("Max split depth reached for chunk, keeping as-is")
            return None

        # Calculate target size with gradual reduction
        target_char_size = max(self.config.max_tokens_per_chunk * 4 // (split_depth + 1), min_size)

        if target_char_size < min_size:
            logger.warning(f"Target chunk size too small ({target_char_size}), keeping oversized chunk")
            return None

        try:
            smaller_splitter = RecursiveCharacterTextSplitter(
                chunk_size=target_char_size,
                chunk_overlap=0,  # No overlap to prevent growth
                length_function=len,  # Use character length
                separators=["\n\n", "\n", ". ", " ", ""],
                keep_separator=False,  # Don't keep separators to save space
            )

            sub_chunks = smaller_splitter.split_text(chunk)

            # Only return sub-chunks if we actually split successfully
            if len(sub_chunks) > 1:
                logger.debug(f"Split chunk into {len(sub_chunks)} pieces at depth {split_depth}")
                return sub_chunks
            else:
                logger.debug(f"Failed to split chunk at depth {split_depth}")
                return None

        except Exception as e:  # noqa: BLE001 — splitter errors vary; return None for caller to handle
            logger.warning(f"Failed to split chunk: {e}")
            return None

    def _create_enhanced_document(
        self,
        chunk: str,
        token_count: int,
        original_index: int,
        split_depth: int,
        metadata: dict[str, Any] | None,
        doc_index: int,
        total_chunks: int,
    ) -> EnhancedDocument:
        """Create an enhanced document with proper metadata."""
        return EnhancedDocument(
            id=f"{(metadata or {}).get('source_file', 'unknown')}_{doc_index}",
            content=chunk,
            metadata={
                **(metadata or {}),
                "chunk_strategy": "token_aware",
                "chunk_index": doc_index,
                "total_chunks": total_chunks,
                "original_chunk_index": original_index,
                "split_depth": split_depth,
            },
            token_count=token_count,
            character_count=len(chunk),
            chunk_index=doc_index,
            total_chunks=total_chunks,
        )


class JsonChunker(BaseChunker):
    """Chunker for JSON documents."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        try:
            json_data = json.loads(text)
        except json.JSONDecodeError:
            logger.warning("Invalid JSON passed to JsonChunker; falling back to recursive splitting.")
            fallback_config = self.config.model_copy(update={"strategy": ChunkingStrategy.RECURSIVE})
            return RecursiveChunker(fallback_config).chunk_text(text, metadata)

        splitter = RecursiveJsonSplitter()
        chunks = splitter.split_text(json_data=json_data)

        return [
            EnhancedDocument(
                id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                content=chunk,
                metadata={
                    **(metadata or {}),
                    "chunk_strategy": "json",
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                },
                token_count=self._count_tokens(chunk) if self._use_token_counting else None,
                character_count=len(chunk),
                chunk_index=i,
                total_chunks=len(chunks),
            )
            for i, chunk in enumerate(chunks)
        ]


class _StructureAwareChunker(BaseChunker):
    """Base for chunkers that split on document structure (headers) then apply size control.

    Oversized sections are recursively split to stay within chunk_size limits —
    adapted from LLM2KG's hybrid chunking approach.
    """

    def _split_oversized_section(self, text: str) -> list[str]:
        """Split a section that exceeds chunk_size using recursive character splitting."""
        length_fn = self._get_length_function()
        overlap = self._calculate_overlap(self.config.chunk_size)
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.config.chunk_size,
            chunk_overlap=overlap,
            length_function=length_fn,
            separators=["\n\n", "\n", ". ", " ", ""],
            keep_separator=True,
        )
        return splitter.split_text(text)

    def _build_docs_from_header_chunks(
        self,
        chunks: list,
        strategy: str,
        metadata: dict[str, Any] | None,
    ) -> list[EnhancedDocument]:
        """Convert header-split LangChain docs to EnhancedDocuments, splitting oversized sections."""
        length_fn = self._get_length_function()
        enhanced_docs = []
        doc_index = 0

        for chunk in chunks:
            text = chunk.page_content
            # Build section metadata from header hierarchy
            md = {"chunk_strategy": strategy, **(metadata or {}), **chunk.metadata}
            for hdr in ("Header 1", "Header 2", "Header 3"):
                if hdr in chunk.metadata:
                    md["section_title"] = chunk.metadata[hdr]
                    break

            # Size control: split oversized sections
            if length_fn(text) > self.config.chunk_size * 1.5:
                sub_texts = self._split_oversized_section(text)
            else:
                sub_texts = [text]

            for sub_text in sub_texts:
                if not sub_text.strip():
                    continue
                enhanced_docs.append(
                    EnhancedDocument(
                        id=f"{(metadata or {}).get('source_file', 'unknown')}_{doc_index}",
                        content=sub_text,
                        metadata={**md, "chunk_index": doc_index},
                        token_count=self._count_tokens(sub_text) if self._use_token_counting else None,
                        character_count=len(sub_text),
                        chunk_index=doc_index,
                    )
                )
                doc_index += 1

        # Backfill total_chunks
        for doc in enhanced_docs:
            doc.total_chunks = len(enhanced_docs)
            doc.metadata["total_chunks"] = len(enhanced_docs)

        return enhanced_docs


class MarkdownChunker(_StructureAwareChunker):
    """Chunker for Markdown documents. Splits on headers, then applies size control."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        splitter = MarkdownHeaderTextSplitter(
            headers_to_split_on=[("#", "Header 1"), ("##", "Header 2"), ("###", "Header 3")]
        )
        chunks = splitter.split_text(text)
        return self._build_docs_from_header_chunks(chunks, "markdown", metadata)


class HtmlChunker(_StructureAwareChunker):
    """Chunker for HTML documents. Splits on headers, then applies size control."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        splitter = HTMLHeaderTextSplitter(
            headers_to_split_on=[("h1", "Header 1"), ("h2", "Header 2"), ("h3", "Header 3")]
        )
        chunks = splitter.split_text(text)
        return self._build_docs_from_header_chunks(chunks, "html", metadata)


class CodeChunker(BaseChunker):
    """Chunker for code documents."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        language = metadata.get("language", "python") if metadata else "python"
        splitter = PythonCodeTextSplitter()
        chunks = splitter.split_text(text)

        return [
            EnhancedDocument(
                id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                content=chunk,
                metadata={
                    **(metadata or {}),
                    "chunk_strategy": "code",
                    "language": language,
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                },
                token_count=self._count_tokens(chunk) if self._use_token_counting else None,
                character_count=len(chunk),
                chunk_index=i,
                total_chunks=len(chunks),
            )
            for i, chunk in enumerate(chunks)
        ]


class DocumentSplitter:
    """Factory for creating chunkers based on strategy."""

    CHUNKERS = {
        ChunkingStrategy.RECURSIVE: RecursiveChunker,
        ChunkingStrategy.CHARACTER: CharacterChunker,
        ChunkingStrategy.TOKEN: TokenAwareChunker,
        ChunkingStrategy.SEMANTIC: SemanticChunker,
        ChunkingStrategy.MARKDOWN: MarkdownChunker,
        ChunkingStrategy.HTML: HtmlChunker,
        ChunkingStrategy.CODE: CodeChunker,
        ChunkingStrategy.JSON: JsonChunker,
    }

    @staticmethod
    def create_chunker(config: ChunkingConfig, embedder: Any | None = None) -> BaseChunker:
        """Create appropriate chunker based on configuration."""
        chunker_class = DocumentSplitter.CHUNKERS.get(config.strategy)

        if chunker_class:
            if config.strategy == ChunkingStrategy.SEMANTIC:
                if not SEMANTIC_CHUNKING_AVAILABLE or embedder is None:
                    return RecursiveChunker(config)
                return SemanticChunker(config, embedder=embedder)
            return chunker_class(config)
        else:
            return RecursiveChunker(config)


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
                strategy_map = {
                    "recursive": ChunkingStrategy.RECURSIVE,
                    "character": ChunkingStrategy.CHARACTER,
                    "semantic": ChunkingStrategy.SEMANTIC,
                    "token": ChunkingStrategy.TOKEN,
                    "markdown": ChunkingStrategy.MARKDOWN,
                    "html": ChunkingStrategy.HTML,
                    "code": ChunkingStrategy.CODE,
                    "json": ChunkingStrategy.JSON,
                }
                merged_config["strategy"] = strategy_map.get(merged_config["strategy"], ChunkingStrategy.RECURSIVE)

            if "length_function" in merged_config:
                length_map = {
                    "character": LengthFunction.CHARACTER,
                    "token": LengthFunction.TOKEN,
                    "word": LengthFunction.WORD,
                }
                merged_config["length_function"] = length_map.get(
                    merged_config["length_function"], LengthFunction.TOKEN
                )

            if "overlap_percentage" in merged_config and "overlap" not in merged_config:
                merged_config["overlap"] = merged_config.pop("overlap_percentage")

            if "chunk_overlap" in merged_config and "overlap" not in merged_config:
                merged_config["overlap"] = merged_config.pop("chunk_overlap")

            # Remove obsolete fields
            merged_config.pop("overlap_strategy", None)
            merged_config.pop("use_percentage_overlap", None)

            configs[doc_type] = ChunkingConfig(**merged_config)

        _cached_configs = configs
        return configs

    except Exception as e:
        logger.error(f"Failed to load chunking config from {config_path}: {e}")
        raise RuntimeError(f"Failed to load chunking configuration: {e}") from e


def get_document_type_config(source_type: str, custom_config: ChunkingConfig | None = None) -> ChunkingConfig:
    """Get chunking configuration for document type."""
    configs = _load_chunking_configs()
    base_config = configs.get(source_type, configs.get("text", ChunkingConfig()))

    if custom_config:
        # Merge custom config with base config
        return ChunkingConfig(**{**base_config.model_dump(), **custom_config.model_dump(exclude_unset=True)})

    return base_config


__all__ = [
    "ChunkingConfig",
    "ChunkingStrategy",
    "DocumentSplitter",
]

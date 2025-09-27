import logging
import os
from abc import ABC
from enum import Enum
from typing import Any

import yaml
from pydantic import BaseModel, Field

# Use LiteLLM for token counting instead of tiktoken for better performance
try:
    import litellm
    LITELLM_AVAILABLE = True
except ImportError:
    LITELLM_AVAILABLE = False
    litellm = None

# Legacy tiktoken fallback (deprecated - prefer LiteLLM)
try:
    import tiktoken
    TIKTOKEN_AVAILABLE = True
except ImportError:
    TIKTOKEN_AVAILABLE = False
    tiktoken = None
from langchain_text_splitters import (
    HTMLHeaderTextSplitter,
    MarkdownHeaderTextSplitter,
    PythonCodeTextSplitter,
    RecursiveCharacterTextSplitter,
    RecursiveJsonSplitter,
)

# Optional imports - gracefully handle missing dependencies
try:
    from langchain_experimental.text_splitter import SemanticChunker

    SEMANTIC_CHUNKING_AVAILABLE = True
except ImportError:
    SEMANTIC_CHUNKING_AVAILABLE = False

try:
    from langchain_openai import OpenAIEmbeddings

    OPENAI_EMBEDDINGS_AVAILABLE = True
except ImportError:
    OPENAI_EMBEDDINGS_AVAILABLE = False

import hashlib

from framework.knowledge.base.document import Document
from framework.knowledge.metadata_extractor import DocumentMetadata, metadata_extractor
from framework.constants import CHARS_PER_TOKEN_ESTIMATE

logger = logging.getLogger(__name__)


def _count_tokens_optimized(text: str, model: str = "gpt-4") -> int:
    """
    Optimized token counting using LiteLLM (preferred) or tiktoken (fallback).
    
    🚀 PERFORMANCE: Uses LiteLLM's fast token counting when available.
    """
    if not text:
        return 0
        
    # Prefer LiteLLM for performance
    if LITELLM_AVAILABLE and litellm:
        try:
            return litellm.token_counter(model=model, text=text)
        except Exception as e:
            logger.debug(f"LiteLLM token counting failed: {e}")
    
    # Fallback to tiktoken if LiteLLM fails
    if TIKTOKEN_AVAILABLE and tiktoken:
        try:
            encoding = tiktoken.get_encoding("cl100k_base")
            return len(encoding.encode(text))
        except Exception as e:
            logger.debug(f"Tiktoken counting failed: {e}")
    
    # Final fallback: character estimation
    return max(1, len(text) // CHARS_PER_TOKEN_ESTIMATE)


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

    # Extract page information if available
    if (
        document_metadata
        and hasattr(document_metadata, "page_count")
        and document_metadata.page_count
    ):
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


class LengthFunction(str, Enum):
    """How to measure chunk length."""

    CHARACTER = "character"
    TOKEN = "token"
    WORD = "word"


class OverlapStrategy(str, Enum):
    """How to handle overlap between chunks."""

    FIXED = "fixed"  # Fixed number of characters/tokens
    PERCENTAGE = "percentage"  # Percentage of chunk size
    SENTENCE = "sentence"  # Complete sentences only


class ChunkingConfig(BaseModel):
    """Configuration for document chunking."""

    # Strategy selection
    strategy: ChunkingStrategy = ChunkingStrategy.RECURSIVE
    length_function: LengthFunction = LengthFunction.TOKEN

    # Size configuration
    chunk_size: int = Field(default=1000, ge=100, le=8000)
    min_chunk_size: int = Field(default=100, ge=50)
    max_chunk_size: int = Field(default=2000, ge=500)

    # Overlap configuration
    overlap_strategy: OverlapStrategy = OverlapStrategy.PERCENTAGE
    chunk_overlap: int = Field(default=200, ge=0)
    overlap_percentage: float = Field(default=0.15, ge=0.0, le=0.5)

    # Token configuration
    encoding_name: str = "cl100k_base"  # GPT-3.5/4 tokenizer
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


class ChunkQualityMetrics(BaseModel):
    """Metrics for evaluating chunk quality."""

    token_count: int
    character_count: int
    word_count: int
    sentence_count: int
    paragraph_count: int
    semantic_coherence_score: float | None = None
    overlap_with_previous: float | None = None
    overlap_with_next: float | None = None


class EnhancedDocument(Document):
    """Document with enhanced chunking metadata."""

    id: str  # Add id field
    quality_metrics: ChunkQualityMetrics | None = None
    chunk_index: int = 0
    total_chunks: int = 0
    document_context: str | None = None
    document_metadata: DocumentMetadata | None = None


class BaseChunker(ABC):
    """Base class for all chunking strategies."""

    def __init__(self, config: ChunkingConfig | None = None, **kwargs):
        # Allow legacy construction via kwargs (strategy, chunk_size, chunk_overlap, etc.)
        self.config = config if config is not None else ChunkingConfig(**kwargs)
        self.tokenizer = None
        if self.config.length_function == LengthFunction.TOKEN:
            # 🚀 PREFER LiteLLM for fast token counting (supports all providers)
            if LITELLM_AVAILABLE and litellm:
                # LiteLLM handles tokenization internally - no need for explicit tokenizer
                logger.debug("Using LiteLLM for token-based chunking (high performance)")
                self.tokenizer = "litellm"  # Flag to use LiteLLM
            elif TIKTOKEN_AVAILABLE and tiktoken:
                try:
                    self.tokenizer = tiktoken.get_encoding(self.config.encoding_name)
                    logger.warning("Using tiktoken fallback (slower than LiteLLM) - consider installing LiteLLM")
                except Exception as e:
                    logger.warning(
                        f"Failed to load tokenizer {self.config.encoding_name}: {e}"
                    )
                    logger.warning("Falling back to character-based length function")
                    self.config.length_function = LengthFunction.CHARACTER
            else:
                logger.warning(
                    "Neither LiteLLM nor tiktoken available. Falling back to character-based length function"
                )
                self.config.length_function = LengthFunction.CHARACTER

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        """Chunk text into documents with enhanced metadata.
        Subclasses should override; default raises NotImplementedError but keeps class concrete for testing.
        """
        raise NotImplementedError("chunk_text must be implemented by subclasses")

    # Compatibility helpers for legacy tests
    def _create_chunk_document(
        self,
        parent_doc: Document,
        content: str,
        chunk_index: int,
        chunk_type: str | None = None,
    ) -> Document:
        """
        Create a chunk Document compatible with legacy tests, setting common chunk fields.
        """
        try:
            ct = (
                chunk_type
                or getattr(self.config, "strategy", ChunkingStrategy.RECURSIVE).value
            )
        except Exception:
            ct = "chunk"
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
        try:
            return getattr(self.config, "strategy", ChunkingStrategy.RECURSIVE)
        except Exception:
            return ChunkingStrategy.RECURSIVE

    def validate_chunks(self, chunks: list[Document]) -> list[str]:
        """
        Basic validation used by legacy tests: flag empty and oversized chunks.
        """
        warnings: list[str] = []
        if any(
            (not getattr(c, "content", "") or not str(c.content).strip())
            for c in chunks
        ):
            warnings.append("Empty chunks detected")
        max_size = getattr(self.config, "chunk_size", 1000)
        if any(len(getattr(c, "content", "") or "") > max_size for c in chunks):
            warnings.append("Oversized chunks detected")
        return warnings

    # Simple semantic coherence estimator for legacy tests
    def calculate_semantic_coherence(self, chunks: list[Document]) -> float:
        if not chunks:
            return 0.0
        # Heuristic: penalize empty/short chunks
        lengths = [len(getattr(c, "content", "") or "") for c in chunks]
        avg = sum(lengths) / len(lengths)
        if avg == 0:
            return 0.0
        variance = sum((l - avg) ** 2 for l in lengths) / len(lengths)
        # Normalize to 0..1 (lower variance -> higher coherence)
        score = 1.0 / (1.0 + (variance / (avg + 1e-6)))
        return max(0.0, min(1.0, score))

    async def chunk_text_with_metadata(
        self,
        text: str,
        file_path: str = None,
        metadata: dict[str, Any] | None = None,
        enable_llm_enrichment: bool = False,
    ) -> list[EnhancedDocument]:
        """Chunk text with enhanced document metadata extraction."""
        # Extract rich document metadata if file path provided
        document_metadata = None
        if file_path:
            try:
                document_metadata = await metadata_extractor.extract_metadata(
                    file_path, text, use_llm=enable_llm_enrichment
                )
                logger.info(f"Extracted rich metadata for {file_path}")
            except Exception as e:
                logger.warning(f"Failed to extract metadata for {file_path}: {e}")

        # Perform chunking
        chunks = self.chunk_text(text, metadata)

        # Enhance chunks with document metadata first
        for chunk in chunks:
            chunk.document_metadata = document_metadata

            # Add metadata to chunk metadata for retrieval
            if document_metadata:
                # Merge with document metadata for files
                enhanced_metadata = {
                    **chunk.metadata,
                    "document_title": document_metadata.title,
                    "document_author": document_metadata.author,
                    "document_type": document_metadata.file_type,
                    "file_size": document_metadata.file_size,
                    "created_date": (
                        document_metadata.created_date.isoformat()
                        if document_metadata.created_date
                        else None
                    ),
                    "modified_date": (
                        document_metadata.modified_date.isoformat()
                        if document_metadata.modified_date
                        else None
                    ),
                    "word_count": document_metadata.word_count,
                    "language": document_metadata.language,
                    "headers": document_metadata.headers,
                    "keywords": document_metadata.keywords,
                    "llm_summary": (
                        document_metadata.summary
                        if hasattr(document_metadata, "summary")
                        else None
                    ),
                }
                chunk.metadata = enhanced_metadata
            else:
                # For cases where document_metadata is None (e.g., URLs),
                # the chunk.metadata already contains the input metadata
                # so we don't need to modify it
                pass

        # Set up neighbor pointers and provenance for all chunks (after metadata enhancement)
        for i, chunk in enumerate(chunks):
            # Set neighbor pointers
            chunk_provenance = {
                "prev_chunk_id": chunks[i - 1].id if i > 0 else None,
                "next_chunk_id": chunks[i + 1].id if i < len(chunks) - 1 else None,
            }

            # Extract provenance information
            chunk_start = chunk.metadata.get("chunk_position", 0)
            chunk_end = chunk_start + len(chunk.content)

            provenance = extract_chunk_provenance(
                text, chunk_start, chunk_end, document_metadata
            )
            chunk_provenance.update(provenance)

            # Update chunk metadata with provenance info
            # Handle both dict and DocumentMetadata objects
            if isinstance(chunk.metadata, dict):
                chunk.metadata.update(chunk_provenance)
            else:
                # DocumentMetadata object - set attributes directly
                for key, value in chunk_provenance.items():
                    setattr(chunk.metadata, key, value)

        return chunks

    def _get_length_function(self):
        """Get the appropriate length function based on configuration."""
        if self.config.length_function == LengthFunction.TOKEN and self.tokenizer:
            if self.tokenizer == "litellm":
                # Use optimized LiteLLM token counting
                return lambda x: _count_tokens_optimized(x, "gpt-4")
            else:
                # Legacy tiktoken fallback
                return lambda x: len(self.tokenizer.encode(x))
        elif self.config.length_function == LengthFunction.WORD:
            return lambda x: len(x.split())
        else:
            return len

    def _calculate_overlap(self, chunk_size: int) -> int:
        """Calculate overlap based on strategy."""
        if self.config.overlap_strategy == OverlapStrategy.PERCENTAGE:
            return int(chunk_size * self.config.overlap_percentage)
        else:
            return self.config.chunk_overlap

    def _calculate_quality_metrics(self, text: str) -> ChunkQualityMetrics:
        """Calculate quality metrics for a chunk."""
        if self.tokenizer == "litellm":
            token_count = _count_tokens_optimized(text, "gpt-4")
        elif self.tokenizer:
            token_count = len(self.tokenizer.encode(text))
        else:
            token_count = 0
        character_count = len(text)
        word_count = len(text.split())
        sentence_count = len([s for s in text.split(".") if s.strip()])
        paragraph_count = len([p for p in text.split("\n\n") if p.strip()])

        return ChunkQualityMetrics(
            token_count=token_count,
            character_count=character_count,
            word_count=word_count,
            sentence_count=sentence_count,
            paragraph_count=paragraph_count,
        )

    def _validate_chunk_quality(
        self, chunk: str, check_max_tokens: bool = True
    ) -> bool:
        """Validate if chunk meets quality requirements."""
        if self.tokenizer:
            if self.tokenizer == "litellm":
                token_count = _count_tokens_optimized(chunk, "gpt-4")
            else:
                token_count = len(self.tokenizer.encode(chunk))
            if token_count < self.config.min_tokens_per_chunk:
                return False
            # Only check max tokens if requested (TokenAwareChunker handles this differently)
            if check_max_tokens and token_count > self.config.max_tokens_per_chunk:
                return False

        if len(chunk.strip()) < self.config.min_chunk_size:
            return False

        return True

    def _add_document_context(
        self, chunks: list[str], metadata: dict[str, Any] | None = None
    ) -> list[str]:
        """Add document context to chunks if enabled."""
        if not self.config.add_document_context or not metadata:
            return chunks

        # Extract context from metadata (title, headers, etc.)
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
        if not self.config.merge_small_chunks or not self.tokenizer:
            return chunks

        merged_chunks = []
        current_chunk = ""

        for chunk in chunks:
            if self.tokenizer == "litellm":
                chunk_tokens = _count_tokens_optimized(chunk, "gpt-4")
                current_tokens = (
                    _count_tokens_optimized(current_chunk, "gpt-4") if current_chunk else 0
                )
            else:
                chunk_tokens = len(self.tokenizer.encode(chunk))
                current_tokens = (
                    len(self.tokenizer.encode(current_chunk)) if current_chunk else 0
                )

            # If current chunk is empty, start with this chunk
            if not current_chunk:
                current_chunk = chunk
                continue

            # If adding this chunk would exceed max tokens, finalize current chunk
            if current_tokens + chunk_tokens > self.config.max_tokens_per_chunk:
                merged_chunks.append(current_chunk)
                current_chunk = chunk
                continue

            # If current chunk is below minimum and we can merge, do it
            if current_tokens < self.config.min_tokens_per_chunk:
                current_chunk = current_chunk + "\n\n" + chunk
            else:
                # Current chunk is good, add it and start new one
                merged_chunks.append(current_chunk)
                current_chunk = chunk

        # Don't forget the last chunk
        if current_chunk:
            merged_chunks.append(current_chunk)

        return merged_chunks


class RecursiveChunker(BaseChunker):
    """Enhanced recursive character text splitter."""

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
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
        current_position = 0

        for i, chunk in enumerate(chunks):
            if not self._validate_chunk_quality(chunk):
                if self.config.discard_short_chunks:
                    continue

            quality_metrics = self._calculate_quality_metrics(chunk)

            # Calculate chunk position in original text
            chunk_start_pos = text.find(chunk, current_position)
            if chunk_start_pos == -1:  # Fallback if find fails
                chunk_start_pos = current_position
            chunk_end_pos = chunk_start_pos + len(chunk)

            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk,
                    metadata={
                        **(metadata or {}),
                        "chunk_strategy": "recursive",
                        "chunk_index": i,
                        "total_chunks": len(chunks),
                        "chunk_position": chunk_start_pos,
                    },
                    quality_metrics=quality_metrics,
                    chunk_index=i,
                    total_chunks=len(chunks),
                )
            )

            current_position = chunk_end_pos

        return enhanced_docs


class SemanticChunker(BaseChunker):
    """Semantic chunking using embeddings."""

    def __init__(self, config: ChunkingConfig, embedder: Any | None = None):
        super().__init__(config)

        if not SEMANTIC_CHUNKING_AVAILABLE:
            logger.warning(
                "Semantic chunking not available, falling back to recursive chunking."
            )
            self.semantic_splitter = None
            return

        # Require an embedder or fall back to a deterministic local embedder; avoid external API defaults
        self.embedder = embedder or _LocalHashEmbeddings()

        try:
            # Try different SemanticChunker API parameter combinations
            semantic_splitter_created = False

            # Try 1: Current API with embeddings parameter
            if not semantic_splitter_created:
                try:
                    self.semantic_splitter = SemanticChunker(embeddings=self.embedder)
                    semantic_splitter_created = True
                    logger.debug("SemanticChunker created with embeddings parameter")
                except TypeError:
                    pass

            # Try 2: Alternative parameter name
            if not semantic_splitter_created:
                try:
                    self.semantic_splitter = SemanticChunker(embedder=self.embedder)
                    semantic_splitter_created = True
                    logger.debug("SemanticChunker created with embedder parameter")
                except TypeError:
                    pass

            # Try 3: Check if it needs a different embeddings interface
            if not semantic_splitter_created:
                try:
                    # Create OpenAI embeddings wrapper if available
                    if OPENAI_EMBEDDINGS_AVAILABLE:
                        from langchain_openai import OpenAIEmbeddings

                        openai_embeddings = OpenAIEmbeddings()
                        self.semantic_splitter = SemanticChunker(
                            embeddings=openai_embeddings
                        )
                        semantic_splitter_created = True
                        logger.debug("SemanticChunker created with OpenAI embeddings")
                except (TypeError, ImportError):
                    pass

            if not semantic_splitter_created:
                raise ValueError(
                    "Could not create SemanticChunker with any supported API"
                )
        except Exception as e:
            logger.error(f"Failed to initialize semantic chunker: {e}")
            logger.warning("Falling back to recursive chunking")
            self.semantic_splitter = None

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        if not self.semantic_splitter:
            # Fallback to recursive chunking
            recursive_chunker = RecursiveChunker(self.config)
            return recursive_chunker.chunk_text(text, metadata)

        try:
            chunks = self.semantic_splitter.split_text(text)
            chunks = self._add_document_context(chunks, metadata)

            enhanced_docs = []
            for i, chunk in enumerate(chunks):
                if not self._validate_chunk_quality(chunk):
                    if self.config.discard_short_chunks:
                        continue

                quality_metrics = self._calculate_quality_metrics(chunk)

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
                        quality_metrics=quality_metrics,
                        chunk_index=i,
                        total_chunks=len(chunks),
                    )
                )

            return enhanced_docs

        except Exception as e:
            logger.error(f"Semantic chunking failed: {e}")
            # Fallback to recursive chunking
            recursive_chunker = RecursiveChunker(self.config)
            return recursive_chunker.chunk_text(text, metadata)


class _LocalHashEmbeddings:
    """
    Lightweight, deterministic embedding stub for semantic chunking without external APIs.
    Produces fixed-length vectors by hashing text into a pseudo-embedding space.
    """

    def __init__(self, dim: int = 384):
        self.dim = dim

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(t) for t in texts]

    def _embed(self, text: str) -> list[float]:
        h = hashlib.sha256(text.encode("utf-8")).digest()
        # Repeat hash to fill dimension deterministically
        vals = []
        idx = 0
        while len(vals) < self.dim:
            byte = h[idx % len(h)]
            val = (byte / 255.0) * 2 - 1  # [-1,1]
            vals.append(val)
            idx += 1
        # L2-normalize
        norm = sum(v * v for v in vals) ** 0.5 or 1.0
        return [v / norm for v in vals]


class TokenAwareChunker(BaseChunker):
    """Token-aware chunking optimized for LLMs."""

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        if not self.tokenizer:
            logger.warning("No tokenizer available, falling back to recursive chunking")
            recursive_chunker = RecursiveChunker(self.config)
            return recursive_chunker.chunk_text(text, metadata)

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

    def _process_chunks_iteratively(
        self, chunks: list[str], metadata: dict[str, Any] | None
    ) -> list[EnhancedDocument]:
        """Process chunks iteratively to handle oversized chunks without recursion."""
        # Constants for readability
        MAX_SPLIT_DEPTH = 5
        MIN_SPLIT_SIZE = 100

        enhanced_docs = []
        chunks_to_process = [(chunk, i, 0) for i, chunk in enumerate(chunks)]

        while chunks_to_process:
            chunk, original_index, split_depth = chunks_to_process.pop(0)
            if self.tokenizer == "litellm":
                token_count = _count_tokens_optimized(chunk, "gpt-4")
            else:
                token_count = len(self.tokenizer.encode(chunk))

            # Skip chunks that don't meet minimum requirements
            if self._should_skip_chunk(token_count):
                continue

            # Handle oversized chunks
            if token_count > self.config.max_tokens_per_chunk:
                sub_chunks = self._split_oversized_chunk(
                    chunk, split_depth, MAX_SPLIT_DEPTH, MIN_SPLIT_SIZE
                )
                if sub_chunks:
                    # Add sub-chunks back to processing queue
                    for sub_chunk in sub_chunks:
                        chunks_to_process.append(
                            (sub_chunk, original_index, split_depth + 1)
                        )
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
        return (
            token_count < self.config.min_tokens_per_chunk
            and self.config.discard_short_chunks
        )

    def _split_oversized_chunk(
        self, chunk: str, split_depth: int, max_depth: int, min_size: int
    ) -> list[str] | None:
        """Attempt to split an oversized chunk into smaller pieces."""
        # Prevent infinite loops
        if split_depth >= max_depth:
            logger.warning("Max split depth reached for chunk, keeping as-is")
            return None

        # Calculate target size with gradual reduction
        target_char_size = max(
            self.config.max_tokens_per_chunk * 4 // (split_depth + 1), min_size
        )

        if target_char_size < min_size:
            logger.warning(
                f"Target chunk size too small ({target_char_size}), keeping oversized chunk"
            )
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
                logger.debug(
                    f"Split chunk into {len(sub_chunks)} pieces at depth {split_depth}"
                )
                return sub_chunks
            else:
                logger.debug(f"Failed to split chunk at depth {split_depth}")
                return None

        except Exception as e:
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
        # Validate chunk quality (but don't check max tokens since we handled that above)
        if not self._validate_chunk_quality(chunk, check_max_tokens=False):
            if self.config.discard_short_chunks:
                logger.debug("Discarding low-quality chunk")

        quality_metrics = self._calculate_quality_metrics(chunk)

        return EnhancedDocument(
            id=f"{(metadata or {}).get('source_file', 'unknown')}_{doc_index}",
            content=chunk,
            metadata={
                **(metadata or {}),
                "chunk_strategy": "token_aware",
                "chunk_index": doc_index,
                "total_chunks": total_chunks,
                "token_count": token_count,
                "original_chunk_index": original_index,
                "split_depth": split_depth,
            },
            quality_metrics=quality_metrics,
            chunk_index=doc_index,
            total_chunks=total_chunks,
        )


class JsonChunker(BaseChunker):
    """Chunker for JSON documents."""

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        splitter = RecursiveJsonSplitter()
        chunks = splitter.split_text(json_data=text)

        enhanced_docs = []
        for i, chunk in enumerate(chunks):
            quality_metrics = self._calculate_quality_metrics(chunk)
            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk,
                    metadata={"chunk_strategy": "json", "chunk_index": i},
                    quality_metrics=quality_metrics,
                )
            )
        return enhanced_docs


class MarkdownChunker(BaseChunker):
    """Chunker for Markdown documents."""

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        splitter = MarkdownHeaderTextSplitter(
            headers_to_split_on=[
                ("#", "Header 1"),
                ("##", "Header 2"),
                ("###", "Header 3"),
            ]
        )
        chunks = splitter.split_text(text)

        enhanced_docs = []
        for i, chunk in enumerate(chunks):
            quality_metrics = self._calculate_quality_metrics(chunk.page_content)
            # Preserve section metadata (header hierarchy) and merge with original metadata
            md = {"chunk_strategy": "markdown", **(metadata or {}), **chunk.metadata}

            # Extract section_title from header metadata for multi-vector use
            if "Header 1" in chunk.metadata:
                md["section_title"] = chunk.metadata["Header 1"]
            elif "Header 2" in chunk.metadata:
                md["section_title"] = chunk.metadata["Header 2"]
            elif "Header 3" in chunk.metadata:
                md["section_title"] = chunk.metadata["Header 3"]

            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk.page_content,
                    metadata=md,
                    quality_metrics=quality_metrics,
                )
            )
        return enhanced_docs


class HtmlChunker(BaseChunker):
    """Chunker for HTML documents."""

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        splitter = HTMLHeaderTextSplitter(
            headers_to_split_on=[
                ("h1", "Header 1"),
                ("h2", "Header 2"),
                ("h3", "Header 3"),
            ]
        )
        chunks = splitter.split_text(text)

        enhanced_docs = []
        for i, chunk in enumerate(chunks):
            quality_metrics = self._calculate_quality_metrics(chunk.page_content)
            # Preserve section metadata and merge with original metadata
            md = {"chunk_strategy": "html", **(metadata or {}), **chunk.metadata}

            # Extract section_title from header metadata for multi-vector use
            if "Header 1" in chunk.metadata:
                md["section_title"] = chunk.metadata["Header 1"]
            elif "Header 2" in chunk.metadata:
                md["section_title"] = chunk.metadata["Header 2"]
            elif "Header 3" in chunk.metadata:
                md["section_title"] = chunk.metadata["Header 3"]

            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk.page_content,
                    metadata=md,
                    quality_metrics=quality_metrics,
                )
            )
        return enhanced_docs


class CodeChunker(BaseChunker):
    """Chunker for code documents."""

    def chunk_text(
        self, text: str, metadata: dict[str, Any] | None = None
    ) -> list[EnhancedDocument]:
        language = metadata.get("language", "python") if metadata else "python"
        splitter = PythonCodeTextSplitter()
        chunks = splitter.split_text(text)

        enhanced_docs = []
        for i, chunk in enumerate(chunks):
            quality_metrics = self._calculate_quality_metrics(chunk)
            enhanced_docs.append(
                EnhancedDocument(
                    id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                    content=chunk,
                    metadata={"chunk_strategy": "code", "language": language},
                    quality_metrics=quality_metrics,
                )
            )
        return enhanced_docs


class DocumentSplitter:
    """Factory for creating chunkers based on strategy."""

    CHUNKERS = {
        ChunkingStrategy.RECURSIVE: RecursiveChunker,
        ChunkingStrategy.CHARACTER: RecursiveChunker,  # Use recursive as base
        ChunkingStrategy.TOKEN: TokenAwareChunker,
        ChunkingStrategy.SEMANTIC: SemanticChunker,
        ChunkingStrategy.MARKDOWN: MarkdownChunker,
        ChunkingStrategy.HTML: HtmlChunker,
        ChunkingStrategy.CODE: CodeChunker,
        ChunkingStrategy.JSON: JsonChunker,
    }

    @staticmethod
    def create_chunker(
        config: ChunkingConfig, embedder: Any | None = None
    ) -> BaseChunker:
        """Create appropriate chunker based on configuration."""

        chunker_class = DocumentSplitter.CHUNKERS.get(config.strategy)

        if chunker_class:
            if config.strategy == ChunkingStrategy.SEMANTIC:
                if not SEMANTIC_CHUNKING_AVAILABLE:
                    logger.warning(
                        "Semantic chunking not available, falling back to recursive."
                    )
                    return RecursiveChunker(config)
                return SemanticChunker(config, embedder=embedder)
            return chunker_class(config)
        else:
            logger.warning(
                f"Unknown chunking strategy: {config.strategy}, falling back to recursive"
            )
            return RecursiveChunker(config)


# Cached configuration to avoid reloading YAML file
_cached_configs: dict[str, ChunkingConfig] | None = None


def _load_chunking_configs() -> dict[str, ChunkingConfig]:
    """Load chunking configurations from YAML file."""
    global _cached_configs

    if _cached_configs is not None:
        return _cached_configs

    # Get the config file path
    config_dir = os.path.dirname(
        os.path.dirname(os.path.dirname(__file__))
    )  # Go up to agentflow/
    config_path = os.path.join(config_dir, "config", "chunking_defaults.yaml")

    try:
        with open(config_path, encoding="utf-8") as f:
            yaml_config = yaml.safe_load(f)

        configs = {}
        global_defaults = yaml_config.get("global_defaults", {})

        for doc_type, type_config in yaml_config.get("document_types", {}).items():
            # Merge type-specific config with global defaults
            merged_config = {**global_defaults, **type_config}

            # Convert strategy string to enum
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
                merged_config["strategy"] = strategy_map.get(
                    merged_config["strategy"], ChunkingStrategy.RECURSIVE
                )

            # Convert length_function string to enum
            if "length_function" in merged_config:
                length_map = {
                    "character": LengthFunction.CHARACTER,
                    "token": LengthFunction.TOKEN,
                    "word": LengthFunction.WORD,
                }
                merged_config["length_function"] = length_map.get(
                    merged_config["length_function"], LengthFunction.TOKEN
                )

            # Convert overlap_strategy string to enum
            if "overlap_strategy" in merged_config:
                overlap_map = {
                    "percentage": OverlapStrategy.PERCENTAGE,
                    "sentence": OverlapStrategy.SENTENCE,
                }
                merged_config["overlap_strategy"] = overlap_map.get(
                    merged_config["overlap_strategy"], OverlapStrategy.PERCENTAGE
                )

            configs[doc_type] = ChunkingConfig(**merged_config)

        _cached_configs = configs
        return configs

    except Exception as e:
        logger.warning(f"Failed to load chunking config from {config_path}: {e}")
        # Fallback to minimal default config
        default_config = ChunkingConfig()
        return {"text": default_config}


def get_document_type_config(
    source_type: str, custom_config: ChunkingConfig | None = None
) -> ChunkingConfig:
    """Get chunking configuration for document type."""
    configs = _load_chunking_configs()
    base_config = configs.get(source_type, configs.get("text", ChunkingConfig()))

    if custom_config:
        # Merge custom config with base config
        return ChunkingConfig(
            **{**base_config.dict(), **custom_config.dict(exclude_unset=True)}
        )

    return base_config


__all__ = [
    "ChunkingConfig",
    "ChunkingStrategy",
    "DocumentSplitter",
    "get_chunking_config",
]

from abc import ABC
import asyncio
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
    MarkdownHeaderTextSplitter,
    PythonCodeTextSplitter,
    RecursiveCharacterTextSplitter,
    RecursiveJsonSplitter,
)
from pydantic import BaseModel, ConfigDict, Field

# tiktoken for token counting (cl100k_base — used by all OpenAI models)
import tiktoken
import yaml

from framework.knowledge.base.document import Document
from framework.knowledge.constants import (
    DEFAULT_CHUNK_SIZE,
    MAX_CONFIGURABLE_CHUNK_SIZE,
    MIN_CONFIGURABLE_CHUNK_SIZE,
    SEMANTIC_BOUNDARY_MODEL,
    SEMANTIC_BOUNDARY_MODEL_IGNORE_PATTERNS,
    SEMANTIC_BOUNDARY_MODEL_REVISION,
)
from framework.knowledge.metadata_extractor import DocumentMetadata, metadata_extractor
from framework.logging.enhanced_logger import get_logger

_TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")

# Page markers emitted by the PDF reader (framework/knowledge/sources/pdf.py).
_PAGE_MARKER_RE = re.compile(r"^--- Page (\d+) ---$", re.MULTILINE)

logger = get_logger()


def _count_tokens(text: str) -> int:
    """Count tokens using tiktoken cl100k_base encoding."""
    if not text:
        return 0
    return len(_TIKTOKEN_ENC.encode(text))


def extract_chunk_provenance(text: str, chunk_start: int, chunk_end: int) -> dict[str, Any]:
    """Extract positional information for a chunk within a document.

    ``page_number`` is derived from the nearest ``--- Page N ---`` marker
    preceding the chunk (the PDF reader embeds these in extracted text).
    Documents without markers get no ``page_number`` at all — a fabricated
    estimate is worse than absence for citations.
    """
    provenance = {
        "chunk_position": chunk_start,
        "chunk_end_position": chunk_end,
        "chunk_length": chunk_end - chunk_start,
    }

    page_number: int | None = None
    for marker in _PAGE_MARKER_RE.finditer(text):
        if page_number is not None and marker.start() > chunk_start:
            break
        page_number = int(marker.group(1))
    if page_number is not None:
        provenance["page_number"] = page_number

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
        "description": "Fixed-size character windows with overlap. Useful for uniform logs, CSV, and plain text.",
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

    async def chunk_text_with_metadata(
        self,
        text: str,
        file_path: str | None = None,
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
            chunk_end = chunk.metadata.get("chunk_end_position", chunk_start + len(chunk.content))

            provenance = extract_chunk_provenance(text, chunk_start, chunk_end)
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
        """Absolute overlap for a chunk size; ``config.overlap`` is a fraction (0.15 = 15%)."""
        return int(chunk_size * self.config.overlap)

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

    def _merge_small_chunks(self, chunks: list[tuple[int, str]]) -> list[tuple[int, str]]:
        """Merge adjacent small chunks to meet minimum token requirements.

        Operates on ``(position, text)`` pairs; a merged chunk keeps the
        position of its first constituent.
        """
        if not self.config.merge_small_chunks or not self._use_token_counting:
            return chunks

        merged_chunks: list[tuple[int, str]] = []
        current_start = 0
        current_chunk = ""
        current_tokens = 0

        for chunk_start, chunk in chunks:
            chunk_tokens = self._count_tokens(chunk)

            if not current_chunk:
                current_start, current_chunk, current_tokens = chunk_start, chunk, chunk_tokens
                continue

            if current_tokens + chunk_tokens > self.config.max_tokens_per_chunk:
                merged_chunks.append((current_start, current_chunk))
                current_start, current_chunk, current_tokens = chunk_start, chunk, chunk_tokens
                continue

            if current_tokens < self.config.min_tokens_per_chunk:
                current_chunk = current_chunk + "\n\n" + chunk
                current_tokens = self._count_tokens(current_chunk)
            else:
                merged_chunks.append((current_start, current_chunk))
                current_start, current_chunk, current_tokens = chunk_start, chunk, chunk_tokens

        if current_chunk:
            merged_chunks.append((current_start, current_chunk))

        return merged_chunks

    def _positioned_chunks(self, text: str, chunks: list[str]) -> list[tuple[int, str]]:
        """Locate each verbatim splitter chunk in the source text.

        Chunks overlap, so the next chunk usually starts *before* the previous
        one ends — the search cursor advances one character past each found
        start, never past the whole chunk.
        """
        positioned: list[tuple[int, str]] = []
        search_from = 0
        for chunk in chunks:
            chunk_start = text.find(chunk[:80], search_from)
            if chunk_start == -1:
                chunk_start = search_from
            positioned.append((chunk_start, chunk))
            search_from = chunk_start + 1
        return positioned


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

        # Positions must come from the verbatim splitter output — the context
        # prefix and merge joins below rewrite chunk text and would break
        # position lookup (and with it page attribution).
        positioned = self._merge_small_chunks(self._positioned_chunks(text, splitter.split_text(text)))
        chunks = self._add_document_context([chunk for _, chunk in positioned], metadata)

        enhanced_docs = []

        for i, ((chunk_start, _), chunk) in enumerate(zip(positioned, chunks, strict=True)):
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


class TokenAwareChunker(BaseChunker):
    """Fixed-size token chunking optimized for LLMs."""

    def chunk_text(self, text: str, metadata: dict[str, Any] | None = None) -> list[EnhancedDocument]:
        if not self._use_token_counting:
            raise RuntimeError(
                "TokenAwareChunker requires TOKEN length function but tokenizer is not available. "
                "The chunking configuration must use token length accounting."
            )

        from chonkie import TokenChunker as ChonkieTokenChunker

        if not text or text.isspace():
            return []

        # ``max_tokens_per_chunk`` is a hard quality limit in the existing
        # config, so the effective Chonkie window cannot exceed it.
        chunk_size = min(self.config.chunk_size, self.config.max_tokens_per_chunk)
        overlap = min(self._calculate_overlap(chunk_size), chunk_size - 1)
        chonkie_chunks = ChonkieTokenChunker(
            tokenizer=cast(Any, _TIKTOKEN_ENC),
            chunk_size=chunk_size,
            chunk_overlap=overlap,
        ).chunk(text)
        chunks = self._add_document_context([chunk.text for chunk in chonkie_chunks], metadata)

        return [
            EnhancedDocument(
                id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                content=chunk,
                metadata={
                    **(metadata or {}),
                    "chunk_strategy": "token_aware",
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                    "original_chunk_index": i,
                    "split_depth": 0,
                    "chunk_position": chonkie_chunk.start_index,
                    "chunk_end_position": chonkie_chunk.end_index,
                },
                token_count=self._count_tokens(chunk),
                character_count=len(chunk),
                chunk_index=i,
                total_chunks=len(chunks),
            )
            for i, (chonkie_chunk, chunk) in enumerate(zip(chonkie_chunks, chunks, strict=True))
        ]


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
            headers_to_split_on=[("#", "Header 1"), ("##", "Header 2"), ("###", "Header 3")],
            strip_headers=False,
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
                from chonkie.embeddings.model2vec import Model2VecEmbeddings
                from huggingface_hub import snapshot_download
                from model2vec import StaticModel

                class _Cl100kBudgetEmbeddings(Model2VecEmbeddings):
                    """Boundary model whose chunker budgets in cl100k tokens.

                    chonkie takes its size tokenizer from the embedding
                    handler; returning the tiktoken encoding keeps semantic
                    ``chunk_size`` in the same units as every other chunker.
                    """

                    def get_tokenizer(self):  # noqa: D102 — contract documented on the class
                        return _TIKTOKEN_ENC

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

    def __init__(self, config: ChunkingConfig | None = None, **kwargs):
        super().__init__(config, **kwargs)
        # Built lazily so construction stays cheap on the event loop; the
        # model loads inside chunk_text, which runs in a worker thread.
        self._chonkie: Any | None = None

    def _chonkie_chunker(self) -> Any:
        if self._chonkie is None:
            try:
                from chonkie.chunker.semantic import SemanticChunker as ChonkieSemanticChunker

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

        return [
            EnhancedDocument(
                id=f"{(metadata or {}).get('source_file', 'unknown')}_{i}",
                content=chunk,
                metadata={
                    **(metadata or {}),
                    "chunk_strategy": "semantic",
                    "chunk_index": i,
                    "total_chunks": len(chunks),
                    "chunk_position": chonkie_chunk.start_index,
                    "chunk_end_position": chonkie_chunk.end_index,
                },
                token_count=self._count_tokens(chunk) if self._use_token_counting else None,
                character_count=len(chunk),
                chunk_index=i,
                total_chunks=len(chunks),
            )
            for i, (chonkie_chunk, chunk) in enumerate(zip(chonkie_chunks, chunks, strict=True))
        ]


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


def get_document_type_config(source_type: str) -> ChunkingConfig:
    """Get chunking configuration for document type.

    Returns a copy so callers can never mutate the cached YAML defaults.
    """
    configs = _load_chunking_configs()
    return configs.get(source_type, configs["text"]).model_copy()


@dataclass(frozen=True)
class ChunkingOverrides:
    """KB-level chunking knobs applied on top of per-document-type YAML defaults.

    ``overlap`` always overrides the YAML per-type value and is a fraction of
    the resolved chunk size, like ``ChunkingConfig.overlap``. ``chunk_size``
    and ``strategy`` override only when explicitly set (``None`` means "use
    the document type's YAML value").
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

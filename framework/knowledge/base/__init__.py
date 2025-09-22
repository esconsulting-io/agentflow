"""
Knowledge Framework Base Classes

This module re-exports the enhanced document model types and defines abstract
bases used across the knowledge system.
"""

from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel  # type: ignore

# Re-export chunking interfaces
# Backward-compat chunking re-exports. Prefer `framework.knowledge.chunking`.
from framework.knowledge.chunking import BaseChunker, ChunkingStrategy  # type: ignore

from .document import (
    ContentType,
    DocumentMetadata,
    LayoutElement,
    ProcessingInfo,
)

# Re-export the enhanced document model and related types
from .document import (
    Document as Document,
)

# Re-export processing interfaces
from .processor import (
    BaseDocumentProcessor,
    CompositeProcessor,
    ProcessingError,
    ProcessingResult,
    ProcessingStage,
)


class ChunkingResult(BaseModel):  # minimal fallback for type stability
    chunks: list[Document]
    original_length: int
    total_chunks: int
    avg_chunk_size: float
    semantic_coherence_score: float | None = None
    boundary_quality_score: float | None = None
    strategy_used: ChunkingStrategy
    processing_time_ms: float
    warnings: list[str] = []  # type: ignore
    errors: list[str] = []  # type: ignore


# Re-export content extractor interfaces
from .extractor import (
    BaseContentExtractor,
    ContentElement,
    ExtractionQuality,
    ExtractionResult,
)


class BaseKnowledgeSource(ABC):
    @abstractmethod
    async def load(self) -> AsyncGenerator[Document, None]:
        pass

    def _configure_chunking(
        self,
        chunking_config: Any | None,
        chunk_size: int,
        chunk_overlap: int,
        document_type: str,
    ) -> Any:
        """
        Helper method to configure chunking with legacy parameter support.

        This eliminates code duplication across all source implementations.
        """
        if chunking_config:
            return chunking_config
        else:
            # Import here to avoid circular imports
            from framework.knowledge.chunking import get_document_type_config

            config = get_document_type_config(document_type)
            config.chunk_size = chunk_size
            config.chunk_overlap = chunk_overlap
            return config


class BaseEmbedder(ABC):
    async def initialize(self) -> None:
        """Optional async initialization hook for heavy models.
        Default is a no-op for embedders that initialize lazily.
        """
        return None

    @abstractmethod
    async def embed_documents(self, documents: list[str]) -> list[list[float]]:
        pass

    @abstractmethod
    async def embed_query(self, query: str) -> list[float]:
        pass

    def get_chroma_embedding_function(self) -> Any | None:
        return None

    def get_embedding_dimension(self) -> int | None:
        """Return embedding dimensionality if known, else None."""
        return None


class BaseVectorDB(ABC):
    @abstractmethod
    async def add_documents(
        self,
        documents: list[Document],
        embeddings: list[list[float]],
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ):
        pass

    @abstractmethod
    async def search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str | None = None,
        **kwargs,
    ) -> list[tuple[Document, float]]:
        pass

    @abstractmethod
    async def save(self, path: str):
        pass

    @abstractmethod
    async def load(self, path: str):
        pass

    @abstractmethod
    def index_exists(self, path: str) -> bool:
        pass


class BaseReranker(ABC):
    @abstractmethod
    async def rerank(self, query: str, documents: list[Document]) -> list[Document]:
        pass


class BaseQueryRewriter(ABC):
    @abstractmethod
    async def rewrite(
        self, query: str, history: list[dict[str, Any]] | None = None
    ) -> str:
        pass


__all__ = [
    "Document",
    "LayoutElement",
    "ContentType",
    "DocumentMetadata",
    "ProcessingInfo",
    "BaseDocumentProcessor",
    "ProcessingResult",
    "ProcessingStage",
    "ProcessingError",
    "CompositeProcessor",
    "BaseChunker",
    "ChunkingStrategy",
    "ChunkingResult",
    "BaseContentExtractor",
    "ContentElement",
    "ExtractionResult",
    "ExtractionQuality",
    "BaseKnowledgeSource",
    "BaseEmbedder",
    "BaseVectorDB",
    "BaseReranker",
    "BaseQueryRewriter",
]

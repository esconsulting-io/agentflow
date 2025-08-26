"""
Knowledge Framework Base Classes

This module re-exports the enhanced document model types and defines abstract
bases used across the knowledge system.
"""

from abc import ABC, abstractmethod
from typing import AsyncGenerator, List, Dict, Any, Tuple, Optional

# Re-export the enhanced document model and related types
from .document import (
    Document as Document,
    LayoutElement,
    ContentType,
    DocumentMetadata,
    ProcessingInfo,
)

# Re-export processing interfaces
from .processor import (
    BaseDocumentProcessor,
    ProcessingResult,
    ProcessingStage,
    ProcessingError,
    CompositeProcessor,
)

# Re-export chunking interfaces
# Backward-compat chunking re-exports. Prefer `framework.knowledge.chunking`.
try:
    from .chunker import (
        BaseChunker,
        ChunkingStrategy,
        ChunkingResult,
    )
except Exception:
    # Fallback to new consolidated module if legacy is removed
    from framework.knowledge.chunking import BaseChunker, ChunkingStrategy  # type: ignore
    from pydantic import BaseModel  # type: ignore
    from typing import List, Optional

    class ChunkingResult(BaseModel):  # minimal fallback for type stability
        chunks: List[Document]
        original_length: int
        total_chunks: int
        avg_chunk_size: float
        semantic_coherence_score: Optional[float] = None
        boundary_quality_score: Optional[float] = None
        strategy_used: ChunkingStrategy
        processing_time_ms: float
        warnings: List[str] = []  # type: ignore
        errors: List[str] = []    # type: ignore

# Re-export content extractor interfaces
from .extractor import (
    BaseContentExtractor,
    ContentElement,
    ExtractionResult,
    ExtractionQuality,
)

class BaseKnowledgeSource(ABC):
    @abstractmethod
    async def load(self) -> AsyncGenerator[Document, None]:
        pass

class BaseEmbedder(ABC):
    async def initialize(self) -> None:
        """Optional async initialization hook for heavy models.
        Default is a no-op for embedders that initialize lazily.
        """
        return None
    @abstractmethod
    async def embed_documents(self, documents: List[str]) -> List[List[float]]:
        pass

    @abstractmethod
    async def embed_query(self, query: str) -> List[float]:
        pass

    def get_chroma_embedding_function(self) -> Optional[Any]:
        return None
    def get_embedding_dimension(self) -> Optional[int]:
        """Return embedding dimensionality if known, else None."""
        return None

class BaseVectorDB(ABC):
    @abstractmethod
    async def add_documents(
        self,
        documents: List[Document],
        embeddings: List[List[float]],
        title_embeddings: Optional[List[List[float]]] = None,
        additional_field_embeddings: Optional[Dict[str, List[List[float]]]] = None,
    ):
        pass

    @abstractmethod
    async def search(self, query_embedding: List[float], top_k: int, threshold: float, query: Optional[str] = None, **kwargs) -> List[Tuple[Document, float]]:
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
    async def rerank(self, query: str, documents: List[Document]) -> List[Document]:
        pass

class BaseQueryRewriter(ABC):
    @abstractmethod
    async def rewrite(self, query: str, history: Optional[List[Dict[str, Any]]] = None) -> str:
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
    "BaseQueryRewriter"
]

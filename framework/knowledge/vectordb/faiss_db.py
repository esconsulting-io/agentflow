"""
FAISS vector database implementation using shared hybrid search components.

This implementation leverages the HybridSearchMixin to provide consistent
search behavior while using FAISS for efficient vector similarity search.
"""

import asyncio
import os
import pickle

import numpy as np

# Fix OpenMP library conflict that causes segfaults with FAISS + sentence-transformers
# This must be set before importing FAISS or torch-based libraries
os.environ.setdefault("KMP_DUPLICATE_LIB_OK", "TRUE")

# FAISS Implementation Configuration
# Set USE_FAISS_NATIVE=True to use native FAISS library (faster but may have OpenMP conflicts)
# Set USE_FAISS_NATIVE=False to use pure Python fallback (stable, no OpenMP issues)
USE_FAISS_NATIVE = os.getenv("USE_FAISS_NATIVE", "false").lower() == "true"

if USE_FAISS_NATIVE:
    try:
        import faiss  # type: ignore
        _faiss_mode = "native"
    except Exception as e:
        faiss = None  # Fallback handled in code paths
        _faiss_mode = f"fallback (native unavailable: {e})"
else:
    faiss = None  # Use pure Python fallback implementation
    _faiss_mode = "fallback (OpenMP-safe)"
    
from typing import Any, Literal

from framework.knowledge.base import BaseVectorDB, Document
from framework.knowledge.exceptions import (
    IndexingError,
    VectorDBError,
    log_and_handle_error,
)
from framework.knowledge.mixins import HybridSearchMixin
from framework.knowledge.search_config import distance_to_similarity
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Log FAISS mode after logger is available
logger.info(f"FAISS vector database mode: {_faiss_mode}")


class FaissVectorDB(BaseVectorDB, HybridSearchMixin):
    """
    FAISS vector database with shared hybrid search functionality.

    This implementation combines FAISS for efficient semantic search with
    shared BM25 keyword search and result fusion capabilities.
    """

    def __init__(self, content_type: str = "general", fusion_strategy: str = "rrf"):
        """
        Initialize FAISS vector database.

        Args:
            content_type: Type of content for appropriate tokenization
            fusion_strategy: Strategy for fusing semantic and keyword results
        """
        # Initialize the mixin first
        super().__init__(content_type=content_type, fusion_strategy=fusion_strategy)

        # FAISS-specific attributes
        self.index: faiss.IndexIDMap | None = None
        self.doc_map: dict[int, Document] = {}  # FAISS_ID -> Document
        self.faiss_to_doc_id: dict[int, str] = {}  # FAISS_ID -> Document.id
        # Note: FAISS is internally thread-safe, no lock needed

        # Register with resource manager
        from framework.knowledge.internals.resource_utils import resource_manager

        resource_manager.register_resource("faiss_db", self)

    def _get_paths(self, path: str) -> tuple[str, str, str]:
        """Helper to get standardized file paths for index and doc map."""
        base_path = path
        index_path = f"{base_path}.faiss"
        doc_map_path = f"{base_path}.pkl"
        bm25_path = f"{base_path}.bm25"
        return index_path, doc_map_path, bm25_path

    async def add_documents(
        self,
        documents: list[Document],
        embeddings: list[list[float]],
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ):
        """
        Add documents to both FAISS index and BM25 index.

        Args:
            documents: List of documents to add
            embeddings: List of embeddings corresponding to documents
        """
        if not documents:
            return

        if len(documents) != len(embeddings):
            raise IndexingError(
                message="Document and embedding count mismatch",
                document_count=len(documents),
                details={"documents": len(documents), "embeddings": len(embeddings)},
            )

        # Initialize FAISS index if needed
        embedding_dim = len(embeddings[0])

        def _faiss_available():
            return (
                faiss is not None
                and hasattr(faiss, "IndexIDMap")
                and hasattr(faiss, "IndexFlatL2")
            )

        if self.index is None:
            if _faiss_available():
                self.index = faiss.IndexIDMap(faiss.IndexFlatL2(embedding_dim))
            else:
                # Minimal in-memory fallback index for tests when FAISS is unavailable
                class _SimpleIndex:
                    def __init__(self, dim: int):
                        self._dim = dim
                        self._vecs = {}

                    @property
                    def ntotal(self):
                        """Return number of vectors in index (FAISS compatibility)."""
                        return len(self._vecs)
                    
                    @property 
                    def d(self):
                        """Return dimension (FAISS compatibility)."""
                        return self._dim

                    def add_with_ids(self, arr, ids):
                        for i, vec in enumerate(arr):
                            self._vecs[int(ids[i])] = vec

                    def search(self, query_arr, k):
                        import numpy as _np

                        q = query_arr[0]
                        # Use negative dot-product as distance surrogate
                        scores = [
                            (-float(_np.dot(q, v)), i)
                            for i, v in self._vecs.items()
                        ]
                        scores.sort()
                        top = scores[:k]
                        dists = _np.array([[s for s, _ in top]], dtype=_np.float32)
                        ids = _np.array([[i for _, i in top]], dtype=_np.int64)
                        return dists, ids

                self.index = _SimpleIndex(embedding_dim)

        # Prepare embeddings and IDs for FAISS
        embedding_array = np.array(embeddings, dtype=np.float32)

        # Create a contiguous range of new FAISS IDs
        start_id = len(self.doc_map)
        faiss_ids = np.arange(start_id, start_id + len(documents))

        # Add to FAISS index (FAISS is internally thread-safe)
        self.index.add_with_ids(embedding_array, faiss_ids)

        # Optional: store title embeddings in a parallel index if provided
        if title_embeddings is not None:
            if not hasattr(self, "title_index") or self.title_index is None:
                if _faiss_available():
                    self.title_index = faiss.IndexIDMap(
                        faiss.IndexFlatL2(len(title_embeddings[0]))
                    )
                else:
                    self.title_index = None
            title_array = np.array(title_embeddings, dtype=np.float32)
            if self.title_index is not None:
                self.title_index.add_with_ids(title_array, faiss_ids)

        # Generic additional per-field indices
        if additional_field_embeddings:
            if not hasattr(self, "field_indices"):
                self.field_indices = {}
            for field_name, field_embs in additional_field_embeddings.items():
                if not field_embs:
                    continue
                if (
                    field_name not in self.field_indices
                    or self.field_indices[field_name] is None
                ):
                    if _faiss_available():
                        self.field_indices[field_name] = faiss.IndexIDMap(
                            faiss.IndexFlatL2(len(field_embs[0]))
                        )
                    else:
                        self.field_indices[field_name] = None
                field_array = np.array(field_embs, dtype=np.float32)
                if self.field_indices[field_name] is not None:
                    self.field_indices[field_name].add_with_ids(field_array, faiss_ids)

        # Update document mappings
        for i, doc in enumerate(documents):
            faiss_id = start_id + i
            self.doc_map[faiss_id] = doc
            self.faiss_to_doc_id[faiss_id] = doc.id

            # Update source document mapping for context expansion
            source_file = doc.metadata.get("source_file")
            if source_file:
                if source_file not in self.source_doc_map:
                    self.source_doc_map[source_file] = []
                self.source_doc_map[source_file].append(doc)

        # Sort source documents by chunk number for context expansion
        for source_file in self.source_doc_map:
            self.source_doc_map[source_file].sort(
                key=lambda d: d.metadata.get("chunk_number", 0)
            )

        # Add documents to BM25 index using the mixin
        self.add_documents_to_bm25(documents)

    async def _semantic_search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        metadata_filters: dict | None = None,
        filters_sql: str | None = None,
    ) -> list[tuple[Document, float]]:
        """
        Perform semantic search using FAISS.

        Args:
            query_embedding: Query vector embedding
            top_k: Number of results to return
            threshold: Minimum similarity threshold
            metadata_filters: Optional metadata filters

        Returns:
            List of (document, score) tuples from semantic search
        """
        if self.index is None:
            return []

        try:
            # Perform FAISS search
            import numpy as np
            
            if not query_embedding or not isinstance(query_embedding, list):
                return []
                
            if self.index is None:
                return []
            
            # Create query array and search (FAISS is internally thread-safe)
            query_array = np.array([query_embedding], dtype=np.float32)
            distances, faiss_ids = self.index.search(query_array, top_k)
            
            results = []
            for faiss_id, distance in zip(faiss_ids[0], distances[0]):
                if faiss_id != -1:
                    # Convert L2 distance to similarity score
                    similarity_score = max(0.0, 1.0 - float(distance))
                    if similarity_score >= threshold:
                        doc = self.doc_map.get(int(faiss_id))
                        if doc:
                            # Add semantic search metadata
                            doc_with_metadata = Document(
                                id=doc.id,
                                content=doc.content,
                                metadata={
                                    **doc.metadata,
                                    "source": "semantic",
                                    "search_source": "semantic",
                                    "semantic_score": similarity_score,
                                    "faiss_distance": float(distance),
                                },
                            )
                            results.append((doc_with_metadata, similarity_score))
            
            return results
        
        except Exception as e:
            # Return empty results if FAISS fails
            return []

    async def _create_document_from_id(self, doc_id: str) -> Document:
        """
        Create a Document object from document ID.

        Args:
            doc_id: Document identifier

        Returns:
            Document object
        """
        # Find the document by its ID across all stored documents
        for faiss_id, doc in self.doc_map.items():
            if doc.id == doc_id:
                return doc

        # If not found, create a minimal document
        content = self.doc_content_map.get(doc_id, "")
        return Document(
            id=doc_id,
            content=content,
            metadata={"error": "Document not found in FAISS mapping"},
        )

    async def search(
        self,
        query_embedding: list[float],
        top_k: int,
        threshold: float,
        query: str | None = None,
        search_type: Literal["semantic", "keyword", "hybrid"] = "semantic",
        context_window: int = 0,
        metadata_filters: dict | None = None,
        **kwargs,
    ) -> list[tuple[Document, float]]:
        """
        Search the FAISS database using the shared hybrid search implementation.

        Args:
            query_embedding: Query vector embedding
            top_k: Number of results to return
            threshold: Minimum similarity threshold
            query: Query string (for keyword search)
            search_type: Type of search to perform
            context_window: Number of surrounding chunks to include
            metadata_filters: Optional metadata filters

        Returns:
            List of (document, score) tuples
        """
        logger.debug(
            f"FaissVectorDB.search called with search_type='{search_type}', top_k={top_k}"
        )
        if metadata_filters:
            logger.debug(f"Metadata filters: {metadata_filters}")

        # Use the shared hybrid search implementation
        return await self.hybrid_search(
            query_embedding=query_embedding,
            query=query or "",
            top_k=top_k,
            threshold=threshold,
            search_type=search_type,
            context_window=context_window,
            metadata_filters=metadata_filters,
            filters_sql=kwargs.get("filters_sql"),
            alpha=kwargs.get("alpha"),
            rrf_k=kwargs.get("rrf_k"),
            freshness_boost=kwargs.get("freshness_boost"),
            freshness_half_life_days=kwargs.get("freshness_half_life_days"),
            title_alpha=kwargs.get("title_alpha"),
            query_title_embedding=kwargs.get("query_title_embedding"),
            field_alphas=kwargs.get("field_alphas"),
            query_field_embeddings=kwargs.get("query_field_embeddings"),
        )

    # Compatibility for legacy tests expecting a tokenizer helper
    def _tokenize_text(self, text: str) -> list[str]:
        return self.tokenizer.tokenize(text)

    async def save(self, path: str):
        """
        Save FAISS index and document mappings to disk.

        Args:
            path: Base path for saving files
        """
        if self.index is None:
            return

        index_path, doc_map_path, bm25_path = self._get_paths(path)
        os.makedirs(os.path.dirname(index_path), exist_ok=True)

        # Save FAISS index (skip when FAISS unavailable and using fallback index)
        if (
            faiss is not None
            and hasattr(faiss, "write_index")
            and hasattr(self.index, "add_with_ids")
        ):
            faiss.write_index(self.index, index_path)

        # Save document mappings
        with open(doc_map_path, "wb") as f:
            pickle.dump(
                {
                    "doc_map": self.doc_map,
                    "source_doc_map": self.source_doc_map,
                    "faiss_to_doc_id": self.faiss_to_doc_id,
                },
                f,
            )

        # Save BM25 data
        if self.bm25_index:
            with open(bm25_path, "wb") as f:
                pickle.dump(
                    {
                        "bm25_index": self.bm25_index,
                        "bm25_corpus": self.bm25_corpus,
                        "doc_content_map": self.doc_content_map,
                        "corpus_to_doc_map": self.corpus_to_doc_map,
                    },
                    f,
                )

    async def load(self, path: str):
        """
        Load FAISS index and document mappings from disk.

        Args:
            path: Base path for loading files
        """
        index_path, doc_map_path, bm25_path = self._get_paths(path)

        if not os.path.exists(index_path) or not os.path.exists(doc_map_path):
            raise VectorDBError(
                message="FAISS index files not found",
                db_type="faiss",
                operation="load",
                details={
                    "index_path": index_path,
                    "doc_map_path": doc_map_path,
                    "index_exists": os.path.exists(index_path),
                    "doc_map_exists": os.path.exists(doc_map_path),
                },
            )

        # Load FAISS index (skip when FAISS unavailable)
        if faiss is not None and hasattr(faiss, "read_index"):
            self.index = faiss.read_index(index_path)
        else:
            # Initialize empty fallback index; cache will be rebuilt on demand
            class _SimpleIndex:
                def __init__(self, dim: int = 384):
                    self._dim = dim
                    self._vecs = {}

                @property
                def ntotal(self):
                    """Return number of vectors in index (FAISS compatibility)."""
                    return len(self._vecs)
                
                @property 
                def d(self):
                    """Return dimension (FAISS compatibility)."""
                    return self._dim

                def add_with_ids(self, arr, ids):
                    for i, vec in enumerate(arr):
                        self._vecs[int(ids[i])] = vec

                def search(self, query_arr, k):
                    import numpy as _np

                    q = query_arr[0]
                    scores = [(-float(_np.dot(q, v)), i) for i, v in self._vecs.items()]
                    scores.sort()
                    top = scores[:k]
                    dists = _np.array([[s for s, _ in top]], dtype=_np.float32)
                    ids = _np.array([[i for _, i in top]], dtype=_np.int64)
                    return dists, ids

            self.index = _SimpleIndex()

        # Load document mappings
        with open(doc_map_path, "rb") as f:
            data = pickle.load(f)
            self.doc_map = data["doc_map"]
            self.source_doc_map = data.get("source_doc_map", {})
            self.faiss_to_doc_id = data.get("faiss_to_doc_id", {})

        # Load BM25 data if available
        if os.path.exists(bm25_path):
            with open(bm25_path, "rb") as f:
                bm25_data = pickle.load(f)

                if isinstance(bm25_data, dict):
                    # New format with all BM25 data
                    self.bm25_index = bm25_data.get("bm25_index")
                    self.bm25_corpus = bm25_data.get("bm25_corpus", [])
                    self.doc_content_map = bm25_data.get("doc_content_map", {})
                    self.corpus_to_doc_map = bm25_data.get("corpus_to_doc_map", [])
                else:
                    # Legacy format: just the BM25 index
                    self.bm25_index = bm25_data
                    self.bm25_corpus = []
                    # Rebuild mappings from document map
                    self._rebuild_bm25_mappings()

    def _rebuild_bm25_mappings(self):
        """Rebuild BM25 mappings from existing document data."""
        self.doc_content_map = {}
        self.corpus_to_doc_map = []

        for faiss_id, doc in self.doc_map.items():
            self.doc_content_map[doc.id] = doc.content
            self.corpus_to_doc_map.append(doc.id)

    def index_exists(self, path: str) -> bool:
        """
        Check if index files exist at the given path.

        Args:
            path: Base path to check

        Returns:
            True if index exists, False otherwise
        """
        index_path, doc_map_path, _ = self._get_paths(path)
        return os.path.exists(index_path) and os.path.exists(doc_map_path)

    def get_stats(self) -> dict[str, Any]:
        """
        Get database statistics.

        Returns:
            Dictionary with database statistics
        """
        faiss_stats = {
            "total_documents": len(self.doc_map),
            "faiss_index_size": self.index.ntotal if self.index else 0,
            "faiss_dimension": self.index.d if self.index else 0,
        }

        bm25_stats = self.get_bm25_stats()

        return {"database_type": "FAISS", **faiss_stats, **bm25_stats}

    async def close(self) -> None:
        """
        Clean up resources and unregister from resource manager.
        """
        try:
            # Clear FAISS index
            if self.index is not None:
                # FAISS doesn't have explicit cleanup, but we can clear references
                self.index = None

            # Clear document mappings
            self.doc_map.clear()
            self.faiss_to_doc_id.clear()

            # Clear BM25 data
            if hasattr(self, "bm25_index"):
                self.bm25_index = None
            if hasattr(self, "bm25_corpus"):
                self.bm25_corpus = []
            if hasattr(self, "doc_content_map"):
                self.doc_content_map.clear()
            if hasattr(self, "corpus_to_doc_map"):
                self.corpus_to_doc_map = []

            # Clear mixin data
            self.source_doc_map.clear()

            # Unregister from resource manager
            from framework.knowledge.internals.resource_utils import resource_manager

            resource_manager.unregister_resource("faiss_db", self)

            logger.debug("FAISS database connection closed and cleaned up")

        except Exception as e:
            logger.error(f"Error during FAISS database cleanup: {e}")
            # Don't re-raise to avoid masking other cleanup errors

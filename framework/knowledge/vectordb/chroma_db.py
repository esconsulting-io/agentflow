"""
ChromaDB vector database implementation using shared hybrid search components.

This implementation leverages the HybridSearchMixin to provide consistent
search behavior while using ChromaDB for persistent vector storage.
"""

import asyncio
import os
from typing import Any, Literal

import chromadb

from framework.knowledge.base import BaseEmbedder, BaseVectorDB, Document
from framework.knowledge.exceptions import (
    VectorDBError,
    log_and_handle_error,
)
from framework.knowledge.mixins import HybridSearchMixin
from framework.knowledge.search_config import distance_to_similarity
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ChromaVectorDB(BaseVectorDB, HybridSearchMixin):
    """
    ChromaDB vector database with shared hybrid search functionality.

    This implementation combines ChromaDB for persistent semantic search with
    shared BM25 keyword search and result fusion capabilities.
    """

    def __init__(
        self,
        path: str,
        collection_name: str,
        embedder: BaseEmbedder,
        content_type: str = "general",
        fusion_strategy: str = "rrf",
    ):
        """
        Initialize ChromaDB vector database.

        Args:
            path: Path for ChromaDB persistent storage
            collection_name: Name of the collection
            embedder: Embedder instance for ChromaDB
            content_type: Type of content for appropriate tokenization
            fusion_strategy: Strategy for fusing semantic and keyword results
        """
        # Initialize the mixin first
        super().__init__(content_type=content_type, fusion_strategy=fusion_strategy)

        # ChromaDB-specific setup (support old/new client interfaces and test stubs)
        try:
            if hasattr(chromadb, "PersistentClient"):
                self.client = chromadb.PersistentClient(path=path)
            elif hasattr(chromadb, "Client"):
                self.client = chromadb.Client(path=path)
            else:
                # Provide a minimal in-memory client/collection for test stubs
                class _InMemoryCollection:
                    def __init__(self, embed_fn):
                        self._embed_fn = embed_fn
                        self._store = {}  # id -> (doc, md, emb)

                    def upsert(self, ids, documents, metadatas):
                        embs = self._embed_fn(documents)
                        for i, _id in enumerate(ids):
                            self._store[_id] = (
                                documents[i],
                                metadatas[i] if i < len(metadatas) else {},
                                embs[i],
                            )

                    def query(self, **kwargs):
                        q_embs = kwargs.get("query_embeddings") or []
                        n = kwargs.get("n_results", 5)
                        if not q_embs:
                            return {
                                "ids": [[]],
                                "documents": [[]],
                                "metadatas": [[]],
                                "distances": [[]],
                            }
                        import numpy as _np

                        q = _np.array(q_embs[0], dtype=_np.float32)
                        scored = []
                        for _id, (doc, md, emb) in self._store.items():
                            v = _np.array(emb, dtype=_np.float32)
                            # negative dot as distance surrogate
                            dist = -float(_np.dot(q, v))
                            scored.append((dist, _id, doc, md))
                        scored.sort(key=lambda x: x[0])
                        top = scored[:n]
                        return {
                            "ids": [[t[1] for t in top]],
                            "documents": [[t[2] for t in top]],
                            "metadatas": [[t[3] for t in top]],
                            "distances": [[t[0] for t in top]],
                        }

                    def get(self, ids):
                        docs, mds = [], []
                        for _id in ids:
                            rec = self._store.get(_id)
                            if rec:
                                docs.append(rec[0])
                                mds.append(rec[1])
                        return {"ids": ids, "documents": docs, "metadatas": mds}

                    def count(self):
                        return len(self._store)

                class _InMemoryClient:
                    def __init__(self, embed_fn):
                        self._embed_fn = embed_fn
                        self._collections = {}

                    def get_or_create_collection(self, name, embedding_function=None):
                        if name not in self._collections:
                            self._collections[name] = _InMemoryCollection(
                                embedding_function or self._embed_fn
                            )
                        return self._collections[name]

                self.client = None  # temp until embedder resolved
        except Exception:
            self.client = None
        self.embedder = embedder  # Store for manual embedding calculations

        embedding_function = embedder.get_chroma_embedding_function()
        if embedding_function is None:
            raise VectorDBError(
                message="Embedder not compatible with ChromaDB",
                db_type="chroma",
                operation="initialization",
                details={"embedder_type": type(embedder).__name__},
            )

        if self.client is None:
            # Build in-memory client now that we have the embedding function
            self.client = _InMemoryClient(embedding_function)
        self.collection = self.client.get_or_create_collection(
            name=collection_name, embedding_function=embedding_function
        )

        self.path = path
        self.collection_name = collection_name
        self._collection_lock = asyncio.Lock()  # Protect ChromaDB collection operations

        # Register with resource manager
        from framework.knowledge.internals.resource_utils import resource_manager

        resource_manager.register_resource("chromadb", self)

    async def add_documents(
        self,
        documents: list[Document],
        embeddings: list[list[float]],
        title_embeddings: list[list[float]] | None = None,
        additional_field_embeddings: dict[str, list[list[float]]] | None = None,
    ):
        """
        Add documents to both ChromaDB collection and BM25 index.

        Args:
            documents: List of documents to add
            embeddings: List of embeddings corresponding to documents
        """
        if not documents:
            return

        # Upsert into ChromaDB collection to avoid duplicates on rebuild
        # Sanitize metadata to scalars per Chroma constraints
        import json

        def _sanitize_metadata(md: dict[str, Any]) -> dict[str, Any]:
            sanitized: dict[str, Any] = {}
            for k, v in (md or {}).items():
                if v is None or isinstance(v, (str, int, float, bool)):
                    sanitized[k] = v
                elif isinstance(v, (list, dict)):
                    try:
                        sanitized[k] = json.dumps(v)
                    except Exception:
                        sanitized[k] = str(v)
                else:
                    # Fallback to string for unsupported types
                    try:
                        sanitized[k] = str(v)
                    except Exception:
                        sanitized[k] = None
            return sanitized

        metadatas_sanitized = [
            _sanitize_metadata(getattr(doc, "metadata", {}) or {}) for doc in documents
        ]

        # Thread-safe ChromaDB operation
        async with self._collection_lock:
            self.collection.upsert(
                ids=[doc.id for doc in documents],
                documents=[doc.content for doc in documents],
                metadatas=metadatas_sanitized,
            )

        # Update source document mapping for context expansion
        for doc in documents:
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
        Perform semantic search using ChromaDB.

        Args:
            query_embedding: Query vector embedding
            top_k: Number of results to return
            threshold: Minimum similarity threshold
            metadata_filters: Optional metadata filters

        Returns:
            List of (document, score) tuples from semantic search
        """
        try:
            # Prepare query parameters
            query_params = {
                "query_embeddings": [query_embedding],
                "n_results": top_k,
            }

            # Add metadata filtering using ChromaDB format
            if metadata_filters:
                chroma_filters = self.convert_filters_to_chroma_format(metadata_filters)
                if chroma_filters:
                    query_params["where"] = chroma_filters

            # Execute search (thread-safe)
            async with self._collection_lock:
                results = self.collection.query(**query_params)

            semantic_results = []
            if results and results["ids"]:
                ids = results["ids"][0]
                docs = results["documents"][0]
                metadatas = results["metadatas"][0]
                distances = results["distances"][0]

                for i, doc_id in enumerate(ids):
                    # Convert distance to similarity score using centralized function
                    similarity = distance_to_similarity(distances[i])

                    if similarity >= threshold:
                        metadata = metadatas[i].copy() if metadatas[i] else {}

                        # Apply additional metadata filtering if ChromaDB filtering wasn't sufficient
                        if not metadata_filters or self.matches_metadata_filters(
                            metadata, metadata_filters
                        ):
                            # Add semantic search metadata
                            metadata.update(
                                {
                                    "source": "semantic",
                                    "search_source": "semantic",
                                    "semantic_score": similarity,
                                    "chroma_distance": float(distances[i]),
                                }
                            )

                            doc = Document(
                                id=doc_id, content=docs[i], metadata=metadata
                            )
                            semantic_results.append((doc, similarity))

            logger.debug(
                f"ChromaDB semantic search: query returned {len(semantic_results)} results above threshold {threshold}"
            )
            return semantic_results

        except Exception as e:
            error_info = log_and_handle_error(
                e,
                {
                    "operation": "semantic_search",
                    "db_type": "chroma",
                    "threshold": threshold,
                    "top_k": top_k,
                },
                level="warning",
            )

            # For search operations, return empty results rather than crash
            return []

    async def _create_document_from_id(self, doc_id: str) -> Document:
        """
        Create a Document object from document ID by querying ChromaDB.

        Args:
            doc_id: Document identifier

        Returns:
            Document object
        """
        try:
            # Get document from ChromaDB (thread-safe)
            async with self._collection_lock:
                chroma_result = self.collection.get(ids=[doc_id])

            if chroma_result["ids"]:
                content = chroma_result["documents"][0]
                metadata = chroma_result["metadatas"][0] or {}

                return Document(id=doc_id, content=content, metadata=metadata)
            else:
                # Document not found in ChromaDB, create minimal version
                content = self.doc_content_map.get(doc_id, "")
                return Document(
                    id=doc_id,
                    content=content,
                    metadata={"error": "Document not found in ChromaDB"},
                )

        except Exception as e:
            logger.warning(f"Failed to create document from ID {doc_id}: {e}")
            content = self.doc_content_map.get(doc_id, "")
            return Document(
                id=doc_id,
                content=content,
                metadata={"error": f"ChromaDB lookup failed: {str(e)}"},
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
        Search the ChromaDB database using the shared hybrid search implementation.

        Args:
            query_embedding: Query vector embedding
            top_k: Number of results to return
            threshold: Minimum similarity threshold
            query: Query string (for keyword search)
            search_type: Type of search to perform
            context_window: Number of surrounding chunks to include
            metadata_filters: Optional metadata filters
            **kwargs: Additional search parameters

        Returns:
            List of (document, score) tuples
        """
        logger.debug(
            f"ChromaDB.search called with search_type='{search_type}', top_k={top_k}"
        )
        if metadata_filters:
            logger.debug(f"Metadata filters: {metadata_filters}")

        # Use the shared hybrid search implementation
        # If DuckDB prefilter provided candidate ids in kwargs, prefer server-side where for Chroma
        # Note: our current path uses filters_sql primarily; for ids, we'd need a different path.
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

    async def save(self, path: str):
        """
        Save ChromaDB data.

        ChromaDB with PersistentClient saves automatically, but we can
        save additional BM25 data if needed.

        Args:
            path: Path for saving additional data (unused for ChromaDB)
        """
        # ChromaDB saves automatically with PersistentClient
        # Could save BM25 index separately if persistence is needed
        pass

    async def load(self, path: str):
        """
        Load ChromaDB data.

        ChromaDB with PersistentClient loads automatically.

        Args:
            path: Path for loading additional data (unused for ChromaDB)
        """
        # ChromaDB loads automatically with PersistentClient
        # Could rebuild BM25 index from existing documents if needed
        try:
            # Rebuild BM25 index from existing documents
            await self._rebuild_bm25_from_chroma()
        except Exception as e:
            logger.warning(f"Failed to rebuild BM25 index from ChromaDB: {e}")

    async def _rebuild_bm25_from_chroma(self):
        """Rebuild BM25 index from existing ChromaDB documents."""
        try:
            # Get all documents from ChromaDB (thread-safe)
            async with self._collection_lock:
                all_docs = self.collection.get()

            if all_docs["ids"]:
                documents = []
                for i, doc_id in enumerate(all_docs["ids"]):
                    content = all_docs["documents"][i]
                    metadata = all_docs["metadatas"][i] or {}

                    doc = Document(id=doc_id, content=content, metadata=metadata)
                    documents.append(doc)

                # Rebuild BM25 index
                self.add_documents_to_bm25(documents)
                logger.debug(f"Rebuilt BM25 index with {len(documents)} documents")

        except Exception as e:
            logger.warning(f"Failed to rebuild BM25 from ChromaDB: {e}")

    def index_exists(self, path: str) -> bool:
        """
        Check if ChromaDB collection exists.

        Args:
            path: Path to check (ChromaDB storage path)

        Returns:
            True if collection exists, False otherwise
        """
        # For ChromaDB, check if the path exists and contains collection data
        return os.path.exists(path)

    async def get_stats(self) -> dict[str, Any]:
        """
        Get database statistics.

        Returns:
            Dictionary with database statistics
        """
        try:
            # Get collection count (thread-safe)
            async with self._collection_lock:
                collection_count = self.collection.count()

            chroma_stats = {
                "total_documents": collection_count,
                "collection_name": self.collection_name,
                "storage_path": self.path,
            }
        except Exception as e:
            logger.warning(f"Failed to get ChromaDB stats: {e}")
            chroma_stats = {
                "total_documents": 0,
                "collection_name": self.collection_name,
                "storage_path": self.path,
                "error": str(e),
            }

        bm25_stats = self.get_bm25_stats()

        return {"database_type": "ChromaDB", **chroma_stats, **bm25_stats}

    async def close(self) -> None:
        """
        Clean up ChromaDB resources and unregister from resource manager.
        """
        try:
            # ChromaDB doesn't have explicit cleanup, but we can clear references
            if hasattr(self, "collection"):
                self.collection = None
            if hasattr(self, "client"):
                self.client = None

            # Unregister from resource manager
            from framework.knowledge.internals.resource_utils import resource_manager

            resource_manager.unregister_resource("chromadb", self)

            logger.debug(
                f"ChromaDB connection closed for collection {self.collection_name}"
            )

        except Exception as e:
            logger.error(f"Error during ChromaDB cleanup: {e}")
            # Don't re-raise to avoid masking other cleanup errors

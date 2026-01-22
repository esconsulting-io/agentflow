"""
Context window expansion for search results.

This module handles expanding search results to include surrounding
chunks from the same source document for better context.
"""

import logging
from typing import Any, Protocol, runtime_checkable

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_context_score

logger = logging.getLogger(__name__)


@runtime_checkable
class ChunkFetcher(Protocol):
    """Protocol for fetching document chunks."""
    
    async def fetch_document_chunks(self, document_id: str) -> list[Document]:
        """Fetch all chunks for a document."""
        ...
    
    async def fetch_neighbor_chunks(
        self,
        document_id: str,
        center_index: int,
        window: int,
    ) -> list[Document]:
        """Fetch neighboring chunks around a center index."""
        ...


class BatchChunkFetcher(Protocol):
    """Extended protocol for batch chunk fetching (optional optimization)."""
    
    async def fetch_neighbor_chunks_batch(
        self,
        requests: list[tuple[str, int, int]],  # (document_id, center_index, window)
    ) -> dict[str, list[Document]]:
        """
        Fetch neighbor chunks for multiple documents in a single batch.
        
        Args:
            requests: List of (document_id, center_index, window) tuples
            
        Returns:
            Dict mapping document_id to list of Documents
        """
        ...


async def expand_context_window(
    results: list[tuple[Document, float]],
    context_window: int,
    source_doc_map: dict[str, list[Document]] | None = None,
    chunk_fetcher: ChunkFetcher | None = None,
) -> list[tuple[Document, float]]:
    """
    Expand results to include surrounding chunks from the same source.
    
    This function supports batch fetching for better performance when
    the chunk_fetcher implements the BatchChunkFetcher protocol.
    
    Args:
        results: Original search results
        context_window: Number of surrounding chunks to include on each side
        source_doc_map: Optional map of source file to document chunks (for in-memory lookup)
        chunk_fetcher: Optional protocol for fetching chunks from database
        
    Returns:
        Expanded results including context chunks
    """
    # Check if batch fetching is available
    supports_batch = (
        chunk_fetcher is not None and 
        hasattr(chunk_fetcher, "fetch_neighbor_chunks_batch")
    )
    
    if supports_batch:
        return await _expand_context_batched(
            results, context_window, source_doc_map, chunk_fetcher
        )
    else:
        return await _expand_context_sequential(
            results, context_window, source_doc_map, chunk_fetcher
        )


async def _expand_context_batched(
    results: list[tuple[Document, float]],
    context_window: int,
    source_doc_map: dict[str, list[Document]] | None,
    chunk_fetcher: Any,
) -> list[tuple[Document, float]]:
    """
    Expand context using batch fetching for better performance.
    
    Collects all fetch requests first, then executes a single batch query.
    """
    expanded_docs: set[str] = set()
    expanded_results: list[tuple[Document, float]] = []
    
    # Phase 1: Identify what needs to be fetched
    docs_needing_fetch: list[tuple[Document, float]] = []  # (doc, score)
    fetch_requests: list[tuple[str, int, int]] = []  # (document_id, center_index, window)
    
    for doc, score in results:
        source_file = doc.metadata.get("source_file")
        
        # Check in-memory map first
        if source_file and source_doc_map and source_file in source_doc_map:
            source_chunks = source_doc_map[source_file]
            _process_source_chunks(
                doc, score, source_chunks, context_window, expanded_docs, expanded_results
            )
        else:
            # Need to fetch from database
            document_id = doc.metadata.get("document_id")
            if document_id:
                center = int(doc.metadata.get("chunk_index", 0) or 0)
                fetch_requests.append((document_id, center, context_window))
                docs_needing_fetch.append((doc, score))
            else:
                # No document_id, include as-is
                if doc.id not in expanded_docs:
                    expanded_results.append((doc, score))
                    expanded_docs.add(doc.id)
    
    # Phase 2: Batch fetch
    if fetch_requests:
        try:
            batch_results = await chunk_fetcher.fetch_neighbor_chunks_batch(fetch_requests)
            
            # Phase 3: Process batch results
            for (doc, score), (document_id, center, window) in zip(
                docs_needing_fetch, fetch_requests, strict=False
            ):
                source_chunks = batch_results.get(document_id, [])
                if source_chunks:
                    _process_source_chunks(
                        doc, score, source_chunks, context_window, expanded_docs, expanded_results
                    )
                else:
                    # No chunks found, include original
                    if doc.id not in expanded_docs:
                        expanded_results.append((doc, score))
                        expanded_docs.add(doc.id)
        except Exception as e:
            logger.warning(f"Batch fetch failed, falling back to sequential: {e}")
            # Fall back to sequential for remaining docs
            for doc, score in docs_needing_fetch:
                if doc.id not in expanded_docs:
                    expanded_results.append((doc, score))
                    expanded_docs.add(doc.id)
    
    return expanded_results


async def _expand_context_sequential(
    results: list[tuple[Document, float]],
    context_window: int,
    source_doc_map: dict[str, list[Document]] | None,
    chunk_fetcher: ChunkFetcher | None,
) -> list[tuple[Document, float]]:
    """
    Expand context using sequential fetching (original implementation).
    """
    expanded_docs: set[str] = set()
    expanded_results: list[tuple[Document, float]] = []

    for doc, score in results:
        source_file = doc.metadata.get("source_file")
        source_chunks: list[Document] | None = None

        # Try in-memory map first
        if source_file and source_doc_map and source_file in source_doc_map:
            source_chunks = source_doc_map[source_file]
        elif chunk_fetcher:
            # Fallback: fetch from backend using document_id
            document_id = doc.metadata.get("document_id")
            if document_id:
                try:
                    if hasattr(chunk_fetcher, "fetch_document_chunks"):
                        source_chunks = await chunk_fetcher.fetch_document_chunks(document_id)
                    elif hasattr(chunk_fetcher, "fetch_neighbor_chunks"):
                        center = int(doc.metadata.get("chunk_index", 0) or 0)
                        source_chunks = await chunk_fetcher.fetch_neighbor_chunks(
                            document_id, center, max(5, context_window)
                        )
                except Exception as e:
                    logger.debug(f"Failed to fetch chunks for document {document_id}: {e}")
                    source_chunks = None

        if source_chunks:
            _process_source_chunks(
                doc, score, source_chunks, context_window, expanded_docs, expanded_results
            )
        else:
            # No context available, include original document
            if doc.id not in expanded_docs:
                expanded_results.append((doc, score))
                expanded_docs.add(doc.id)

    return expanded_results


def _process_source_chunks(
    doc: Document,
    score: float,
    source_chunks: list[Document],
    context_window: int,
    expanded_docs: set[str],
    expanded_results: list[tuple[Document, float]],
) -> None:
    """
    Process source chunks and add to results (shared by batched and sequential).
    """
    # Find the primary document in source chunks
    primary_index = next(
        (i for i, source_doc in enumerate(source_chunks) if source_doc.id == doc.id),
        -1,
    )

    if primary_index != -1:
        # Include surrounding chunks
        start = max(0, primary_index - context_window)
        end = min(len(source_chunks), primary_index + context_window + 1)

        for i in range(start, end):
            chunk = source_chunks[i]
            if chunk.id not in expanded_docs:
                # Use original score for primary chunk, calculate context score for others
                if i == primary_index:
                    chunk_score = score
                else:
                    distance_from_match = abs(i - primary_index)
                    chunk_score = get_context_score(score, distance_from_match)

                # Create context document with enriched metadata
                context_doc = _create_context_document(
                    chunk=chunk,
                    primary_doc=doc,
                    is_primary=(i == primary_index),
                    distance=abs(i - primary_index),
                )

                expanded_results.append((context_doc, chunk_score))
                expanded_docs.add(chunk.id)
    else:
        # Primary doc not found in source chunks, include original
        if doc.id not in expanded_docs:
            expanded_results.append((doc, score))
            expanded_docs.add(doc.id)


def _create_context_document(
    chunk: Document,
    primary_doc: Document,
    is_primary: bool,
    distance: int,
) -> Document:
    """Create a context document with proper metadata."""
    # Create mutable metadata dict
    if hasattr(chunk.metadata, "model_dump"):
        chunk_metadata = chunk.metadata.model_dump()
    elif isinstance(chunk.metadata, dict):
        chunk_metadata = dict(chunk.metadata)
    else:
        chunk_metadata = dict(chunk.metadata) if chunk.metadata else {}
    
    # Add context markers
    chunk_metadata["is_context_chunk"] = not is_primary
    chunk_metadata["context_distance"] = distance

    # Copy search metadata from primary result
    primary_metadata = primary_doc.metadata
    
    # Get source from primary
    if hasattr(primary_metadata, "get"):
        source = primary_metadata.get("source")
    else:
        source = getattr(primary_metadata, "source", None)
    
    # Use safe default if source not set
    if not source:
        source = "semantic"
    
    # Copy essential fields
    chunk_metadata["source"] = source
    chunk_metadata["search_source"] = source
    
    # Copy scores if available
    for score_field in ["semantic_score", "bm25_score", "bm25_normalized_score", "score"]:
        if hasattr(primary_metadata, "get"):
            val = primary_metadata.get(score_field)
        else:
            val = getattr(primary_metadata, score_field, None)
        
        if val is not None:
            chunk_metadata[score_field] = val

    return Document(
        id=chunk.id,
        content=chunk.content,
        metadata=chunk_metadata,
    )


async def _fetch_neighbor_fallback(
    doc: Document,
    score: float,
    context_window: int,
    chunk_fetcher: Any,
    expanded_results: list[tuple[Document, float]],
    expanded_docs: set[str],
) -> tuple[list[tuple[Document, float]], set[str]]:
    """Fallback to fetch neighbors from database."""
    try:
        document_id = doc.metadata.get("document_id")
        center_index = doc.metadata.get("chunk_index", 0)
        
        if document_id and chunk_fetcher and hasattr(chunk_fetcher, "fetch_neighbor_chunks"):
            neighbor_chunks = await chunk_fetcher.fetch_neighbor_chunks(
                document_id, int(center_index), context_window
            )
            
            # Recompute primary within returned neighbors
            p_idx = next((i for i, c in enumerate(neighbor_chunks) if c.id == doc.id), 0)
            
            for i, chunk in enumerate(neighbor_chunks):
                if chunk.id in expanded_docs:
                    continue
                
                if i == p_idx:
                    cscore = score
                else:
                    cscore = get_context_score(score, abs(i - p_idx))
                
                context_doc = _create_context_document(
                    chunk=chunk,
                    primary_doc=doc,
                    is_primary=(i == p_idx),
                    distance=abs(i - p_idx),
                )
                
                expanded_results.append((context_doc, cscore))
                expanded_docs.add(chunk.id)
    except Exception as e:
        logger.debug(f"Neighbor fetch fallback failed: {e}")
        # Include original if not already included
        if doc.id not in expanded_docs:
            expanded_results.append((doc, score))
            expanded_docs.add(doc.id)
    
    return expanded_results, expanded_docs


def enrich_context_source_metadata(
    results: list[tuple[Document, float]],
) -> list[tuple[Document, float]]:
    """
    Re-apply source metadata to all results including context chunks.
    
    The context expansion creates new Documents that need source fields.
    
    Args:
        results: Results with context chunks
        
    Returns:
        Results with source metadata properly set
    """
    enriched_results = []
    
    for doc, score in results:
        metadata = getattr(doc, "metadata")
        if metadata:
            # Check if source field already exists
            source_val = None
            if hasattr(metadata, "source") and metadata.source:
                source_val = metadata.source
            elif hasattr(metadata, "get") and metadata.get("source"):
                source_val = metadata.get("source")
            elif hasattr(metadata, "custom"):
                custom = getattr(metadata, "custom", {})
                source_val = custom.get("source") if isinstance(custom, dict) else None
            
            # If no source field, infer from available scores
            if not source_val:
                has_semantic = (
                    (hasattr(metadata, "semantic_score") and metadata.semantic_score is not None) or
                    (hasattr(metadata, "get") and metadata.get("semantic_score") is not None) or
                    (hasattr(metadata, "custom") and 
                     isinstance(getattr(metadata, "custom", {}), dict) and
                     getattr(metadata, "custom", {}).get("semantic_score") is not None)
                )
                has_keyword = (
                    (hasattr(metadata, "bm25_normalized_score") and metadata.bm25_normalized_score is not None) or
                    (hasattr(metadata, "get") and metadata.get("bm25_normalized_score") is not None) or
                    (hasattr(metadata, "custom") and 
                     isinstance(getattr(metadata, "custom", {}), dict) and
                     getattr(metadata, "custom", {}).get("bm25_normalized_score") is not None)
                )
                
                if has_semantic and has_keyword:
                    source_val = "both"
                elif has_semantic:
                    source_val = "semantic"
                elif has_keyword:
                    source_val = "keyword"
                else:
                    source_val = "semantic"  # Default
                
                # Set source field at top level
                if hasattr(metadata, "source"):
                    metadata.source = source_val
                elif hasattr(metadata, "__setitem__"):
                    metadata["source"] = source_val
        
        enriched_results.append((doc, score))
    
    return enriched_results

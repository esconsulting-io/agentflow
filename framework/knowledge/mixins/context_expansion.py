"""
Context window expansion for search results.

This module handles expanding search results to include surrounding
chunks from the same source document for better context.
"""

from typing import Protocol

from framework.knowledge.base import Document
from framework.knowledge.search_config import get_context_score
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ChunkFetcher(Protocol):
    """Protocol for batched neighbor-chunk fetching."""

    async def fetch_neighbor_chunks_batch(
        self,
        requests: list[tuple[str, int, int]],  # (document_id, center_index, window)
    ) -> dict[str, list[Document]]:
        """Fetch neighbor chunks for multiple documents in a single batch."""
        ...


async def expand_final_results(
    documents: list[Document],
    context_window: int,
    chunk_fetcher: "ChunkFetcher",
) -> list[Document]:
    """Attach surrounding chunks to the FINAL ranked results.

    This is the single context-expansion stage in the search pipeline: it runs
    after fusion, reranking, and MMR, so neighbor chunks never participate in
    ranking — they are attached to the surviving winners only (marked
    ``is_context_chunk`` with a distance-decayed score) and the returned list
    can exceed the caller's top_k by those neighbors.

    Every input document must carry a ``score`` in metadata (set by the search
    pipeline); neighbors keep their decayed ordering score in metadata so
    downstream formatting stays honest.
    """
    scored: list[tuple[Document, float]] = []
    for doc in documents:
        score = doc.metadata.get("score")
        if score is None:
            raise ValueError(f"Document missing 'score' in metadata for context expansion. Doc ID: {doc.id}")
        scored.append((doc, float(score)))

    expanded = await expand_context_window(scored, context_window, chunk_fetcher=chunk_fetcher)
    # ``expand_context_window`` re-emits every chunk as a rebuilt copy of the
    # fetched row — including a winner that sits inside another winner's
    # window, which it would demote to a context chunk with a decayed score.
    # Winners are FINAL ranked results: restore their original documents and
    # scores so none is demoted and no pipeline metadata (rrf_score,
    # fusion_sources, citation fields, ...) is lost.
    winners = {doc.id: (doc, score) for doc, score in scored}
    expanded = [winners.get(doc.id, (doc, score)) for doc, score in expanded]
    expanded = enrich_context_source_metadata(expanded)
    expanded.sort(key=lambda x: (-float(x[1] or 0.0), str(getattr(x[0], "id", ""))))

    results: list[Document] = []
    for doc, score in expanded:
        if doc.metadata.get("is_context_chunk"):
            doc.metadata["score"] = score
        doc.metadata["neighboring_chunks_applied"] = True
        results.append(doc)
    return results


async def expand_context_window(
    results: list[tuple[Document, float]],
    context_window: int,
    chunk_fetcher: ChunkFetcher,
) -> list[tuple[Document, float]]:
    """
    Expand results to include surrounding chunks from the same document.

    All neighbor windows are fetched in one batched query.

    Args:
        results: Original search results
        context_window: Number of surrounding chunks to include on each side
        chunk_fetcher: Batched neighbor-chunk fetcher (the vector DB)

    Returns:
        Expanded results including context chunks
    """
    expanded_docs: set[str] = set()
    expanded_results: list[tuple[Document, float]] = []

    docs_needing_fetch: list[tuple[Document, float]] = []
    fetch_requests: list[tuple[str, int, int]] = []  # (document_id, center_index, window)
    for doc, score in results:
        document_id = doc.metadata.get("document_id")
        if document_id:
            center = int(doc.metadata.get("chunk_index", 0) or 0)
            fetch_requests.append((document_id, center, context_window))
            docs_needing_fetch.append((doc, score))
        elif doc.id not in expanded_docs:
            # No document_id, include as-is
            expanded_results.append((doc, score))
            expanded_docs.add(doc.id)

    if fetch_requests:
        try:
            batch_results = await chunk_fetcher.fetch_neighbor_chunks_batch(fetch_requests)
        except Exception as e:  # noqa: BLE001 — expansion is additive; keep the winners unexpanded
            logger.warning(f"Neighbor-chunk batch fetch failed, returning results unexpanded: {e}")
            batch_results = {}
        for (doc, score), (document_id, _center, _window) in zip(docs_needing_fetch, fetch_requests, strict=True):
            source_chunks = batch_results.get(document_id, [])
            if source_chunks:
                _process_source_chunks(doc, score, source_chunks, context_window, expanded_docs, expanded_results)
            elif doc.id not in expanded_docs:
                # No chunks found, include original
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
    primary_md = primary_doc.metadata
    source = primary_md.get("source") or "semantic"

    # Start from chunk metadata, overlay context markers and primary search scores
    chunk_metadata = {
        **chunk.metadata,
        "is_context_chunk": not is_primary,
        "context_distance": distance,
        "source": source,
        "search_source": source,
    }

    # Copy scores from primary result
    for score_field in ("semantic_score", "lexical_rank", "fts_rank", "score"):
        val = primary_md.get(score_field)
        if val is not None:
            chunk_metadata[score_field] = val

    return Document(id=chunk.id, content=chunk.content, metadata=chunk_metadata)


def enrich_context_source_metadata(
    results: list[tuple[Document, float]],
) -> list[tuple[Document, float]]:
    """
    Ensure all results (including context chunks) have a source field.

    If source is missing, infer it from which score fields are present.
    """
    for doc, _score in results:
        md = doc.metadata
        if md.get("source"):
            continue

        has_semantic = md.get("semantic_score") is not None
        has_keyword = md.get("lexical_rank") is not None or md.get("fts_rank") is not None

        if has_semantic and has_keyword:
            md["source"] = "both"
        elif has_semantic:
            md["source"] = "semantic"
        elif has_keyword:
            md["source"] = "keyword"
        else:
            md["source"] = "semantic"

    return results

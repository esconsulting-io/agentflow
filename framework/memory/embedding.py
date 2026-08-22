"""Embedding helpers for hybrid archival-memory recall.

Memory pins itself to the default embedder so the stored vector always matches
the ``memories.content_embedding`` column dimension (see migration
``0108_memory_archival_embedding``). There is no per-tenant memory embedder
override — a divergent dimension would silently break the fixed-width vector
column, so the dimension is asserted at construction.
"""

from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.knowledge.constants import DEFAULT_EMBEDDING_DIMENSION
from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

# Pinned to the migration's ``vector(1536)`` column width.
MEMORY_EMBEDDING_DIM = DEFAULT_EMBEDDING_DIMENSION

_embedder: LiteLLMEmbedder | None = None


def get_memory_embedder() -> LiteLLMEmbedder:
    """Return the process-wide default embedder used for memory vectors."""
    global _embedder
    if _embedder is None:
        embedder = LiteLLMEmbedder(
            model=DEFAULT_EMBEDDING_MODEL,
            dimensions=MEMORY_EMBEDDING_DIM,
            resolve_tenant_model_policy=False,
        )
        resolved_dim = embedder.get_embedding_dimension()
        if resolved_dim != MEMORY_EMBEDDING_DIM:
            raise RuntimeError(
                f"memory embedder dimension {resolved_dim} does not match the pinned "
                f"content_embedding column width {MEMORY_EMBEDDING_DIM}"
            )
        _embedder = embedder
    return _embedder


def _validate_vector(vector: list[float]) -> list[float]:
    if len(vector) != MEMORY_EMBEDDING_DIM:
        raise RuntimeError(f"memory embedding has dimension {len(vector)}, expected {MEMORY_EMBEDDING_DIM}")
    return vector


async def embed_memory_query(query: str) -> list[float]:
    """Embed a recall query. Raises on failure — callers decide how to degrade."""
    return _validate_vector(await get_memory_embedder().embed_query(query))


async def embed_memory_contents(contents: list[str]) -> list[list[float]]:
    """Embed archival memory contents in one batched call (order preserved)."""
    if not contents:
        return []
    vectors = await get_memory_embedder().embed_documents(contents)
    if len(vectors) != len(contents):
        raise RuntimeError(f"memory embedder returned {len(vectors)} vectors for {len(contents)} inputs")
    return [_validate_vector(vector) for vector in vectors]
